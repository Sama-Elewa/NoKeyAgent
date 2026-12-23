#Requires AutoHotkey v2.0

g_PythonPid := 0
for _, arg in A_Args {
    if RegExMatch(arg, "^--owner-pid=(\d+)$", &m) {
        g_PythonPid := Integer(m[1])
    }
}
g_AgentRoot := RegExReplace(A_ScriptDir, "\\ahk$", "")
g_HeartbeatFile := g_AgentRoot . "\state\orchestrator.heartbeat"
g_StartTick := A_TickCount
SetTimer(WatchOwnerPythonProcess, 1500)

WatchOwnerPythonProcess() {
    global g_PythonPid, g_HeartbeatFile, g_StartTick
    if (g_PythonPid > 0) {
        if !ProcessExist(g_PythonPid) {
            ExitApp()
        }
        try {
            proc := ComObjGet("winmgmts:").ExecQuery("SELECT CommandLine FROM Win32_Process WHERE ProcessId = " . g_PythonPid)
            found := false
            for p in proc {
                found := true
                cmd := p.CommandLine ? p.CommandLine : ""
                if (cmd != "" && !InStr(cmd, "main.py")) {
                    ExitApp()
                }
            }
            if (!found && !ProcessExist(g_PythonPid)) {
                ExitApp()
            }
        } catch {
            ; Ignore transient WMI errors; rely on ProcessExist and heartbeat checks.
        }
    }
    if ((A_TickCount - g_StartTick) > 10000 && FileExist(g_HeartbeatFile)) {
        try {
            rawTs := Trim(FileRead(g_HeartbeatFile, "UTF-8"))
            hbEpoch := Float(rawTs)
            nowEpoch := DateDiff(A_NowUTC, "19700101000000", "Seconds")
            if ((nowEpoch - hbEpoch) > 8) {
                ExitApp()
            }
        } catch {
            try {
                ageSec := DateDiff(A_Now, FileGetTime(g_HeartbeatFile, "M"), "Seconds")
                if (ageSec > 8) {
                    ExitApp()
                }
            } catch {
                ; File may have been replaced or unlinked concurrently.
            }
        }
    }
}
#SingleInstance Force
#UseHook

Persistent()

; ============================================================
; USER-CONFIGURABLE HOTKEYS (change HOTKEY_TRIGGER if it clashes)
; ============================================================
HOTKEY_MANUAL    := "^!m"   ; Ctrl+Alt+M  -> Manually send clipboard as incoming.json
HOTKEY_TRIGGER   := "^!s"   ; Ctrl+Alt+S  -> Enter capture / Resume
HOTKEY_CALIBRATE := "^!c"   ; Ctrl+Alt+C  -> 3-step (keyboard copy) or 4-step (click copy) calibrator
HOTKEY_RESTART   := "^!r"   ; Ctrl+Alt+R  -> Safety restart (signals Python + reloads AHK)
HOTKEY_QUIT      := "^!q"   ; Ctrl+Alt+Q  -> Safety quit (signals Python + exits AHK)

; ============================================================
; PATHS (auto-resolved relative to parent of ahk\)
; ============================================================
BASE_DIR := ""
SplitPath(A_ScriptDir, , &BASE_DIR)
SETTINGS_PATH := BASE_DIR . "\config\settings.json"
PROFILES_DIR  := BASE_DIR . "\ahk\profiles"
CAL_PATH      := BASE_DIR . "\state\ahk_calibration.json"
IPC_DIR       := BASE_DIR . "\ipc"
OUTGOING_PATH := IPC_DIR . "\outgoing.txt"
INCOMING_PATH := IPC_DIR . "\incoming.json"
STATUS_PATH   := IPC_DIR . "\status.json"
EVENT_PATH    := IPC_DIR . "\ahk_event.json"

CoordMode("Mouse", "Client")
CoordMode("Pixel", "Client")

global gCfg := Map()
global gLastCmdId := 0
global gLastState := ""
global gLastTurn := 0
global gCancelCapture := false
global gBusy := false
global gCalStep := 0
global gCalData := Map()
global gActiveProfile := ""
global gProfileError := ""
global gHealth := "uncalibrated"
global gHealthDetail := ""
global gConsecFailures := 0
global gLastHealthCheck := 0

LoadConfig()
SyncInitialCommandId()
RefreshHealth(true)

Hotkey(HOTKEY_TRIGGER, OnTriggerHotkey)
Hotkey(HOTKEY_CALIBRATE, OnCalibrateHotkey)
Hotkey(HOTKEY_RESTART, OnRestartHotkey)
Hotkey(HOTKEY_QUIT, OnQuitHotkey)
Hotkey(HOTKEY_MANUAL, OnManualCaptureHotkey)

SetTimer(PollStatus, gCfg["poll_interval_ms"])
ShowStartupTip()

; ============================================================
; HOTKEY HANDLERS
; ============================================================
OnTriggerHotkey(*) {
    global gCfg, EVENT_PATH
    hwnd := WinExist("A")
    title := hwnd ? WinGetTitle("ahk_id " . hwnd) : ""
    proc := hwnd ? WinGetProcessName("ahk_id " . hwnd) : ""

    haystack := title
    if (gCfg["capture_selection"]) {
        oldClip := ClipboardAll()
        A_Clipboard := ""
        Send("^c")
        if (ClipWait(0.3))
            haystack .= "`n" . SubStr(A_Clipboard, 1, 500)
        A_Clipboard := oldClip
    }

    kwMatch := ""
    regex := gCfg["keyword_regex"]
    if (regex != "" && RegExMatch(haystack, regex, &m))
        kwMatch := m[0]

    json := '{'
        . '"event":"trigger",'
        . '"hwnd":' . Integer(hwnd) . ','
        . '"title":"' . JsonEscape(title) . '",'
        . '"process":"' . JsonEscape(proc) . '",'
        . '"keyword_match":"' . JsonEscape(kwMatch) . '",'
        . '"timestamp":"' . FormatTime(, "yyyy-MM-ddTHH:mm:ss") . '"'
        . '}'

    AtomicWriteUtf8Raw(EVENT_PATH, json)
    tip := "Trigger sent (" . (proc != "" ? proc : "window") . ")"
    if (kwMatch != "")
        tip .= " | match: " . kwMatch
    ShowTip(tip, 1500)
}

OnCalibrateHotkey(*) {
    global gCalStep, gCalData, gCfg, CAL_PATH
    MouseGetPos(, , &hoverHwnd)
    if (!hoverHwnd) {
        ShowTip("No window detected under mouse cursor.", 2500)
        return
    }
    if (WinExist("A") != hoverHwnd) {
        WinActivate("ahk_id " . hoverHwnd)
        if !WinWaitActive("ahk_id " . hoverHwnd, , 2) {
            ShowTip("Could not activate window under mouse.", 2500)
            return
        }
        Sleep(80)
    }
    MouseGetPos(&cx, &cy)

    copyMode := gCfg["copy_mode"]
    totalSteps := (copyMode = "click") ? 4 : 3
    windowChanged := (gCalStep > 0 && gCalData.Has("chat_hwnd") && Integer(hoverHwnd) != Integer(gCalData["chat_hwnd"]))

    if (gCalStep = 0 || windowChanged) {
        winTitle := WinGetTitle("ahk_id " . hoverHwnd)
        gCalData := Map()
        gCalData["chat_hwnd"] := Integer(hoverHwnd)
        gCalData["chat_window_title_hint"] := winTitle
        gCalData["chat_input_x"] := Integer(cx)
        gCalData["chat_input_y"] := Integer(cy)
        gCalStep := 1
        prefix := windowChanged ? "Window changed - restarted calibration.`n" : ""
        ShowTip(
            prefix
            . "Step 1/" . totalSteps . " saved (Chat Input: " . cx . "," . cy . " | hwnd " . hoverHwnd . ").`n"
            . "Make sure the model is IDLE, hover over the Stop/Send pixel, and press Ctrl+Alt+C.",
            6500
        )
        return
    }

    if (gCalStep = 1) {
        col := PixelGetColor(cx, cy)
        gCalData["stop_btn_x"] := Integer(cx)
        gCalData["stop_btn_y"] := Integer(cy)
        gCalData["stop_btn_idle_color"] := col
        gCalStep := 2
        ShowTip(
            "Step 2/" . totalSteps . " saved (Idle pixel: " . col . " at " . cx . "," . cy . ").`n"
            . "Hover over empty space inside the chat scroll pane (not the sidebar or input box), and press Ctrl+Alt+C.",
            6500
        )
        return
    }

    if (gCalStep = 2) {
        gCalData["scroll_click_x"] := Integer(cx)
        gCalData["scroll_click_y"] := Integer(cy)

        if (copyMode = "click") {
            gCalStep := 3
            ShowTip(
                "Step 3/4 saved (Scroll click: " . cx . "," . cy . ").`n"
                . "Scroll to the very bottom, hover over the Copy button, and press Ctrl+Alt+C.",
                6500
            )
            return
        }

        ; Keyboard copy mode finishes at Step 3/3; preserve any prior click coordinates
        gCalData["copy_btn_x"] := Integer(gCfg.Get("copy_btn_x", 0))
        gCalData["copy_btn_y"] := Integer(gCfg.Get("copy_btn_y", 0))
        gCalStep := 0
        FinishCalibration(totalSteps, copyMode)
        return
    }

    gCalData["copy_btn_x"] := Integer(cx)
    gCalData["copy_btn_y"] := Integer(cy)
    gCalStep := 0
    FinishCalibration(totalSteps, copyMode)
}

FinishCalibration(totalSteps, copyMode) {
    global gCalData, CAL_PATH, gConsecFailures, gHealth, gHealthDetail
    SaveCalibration(CAL_PATH, gCalData)
    gConsecFailures := 0
    LoadConfig()
    RefreshHealth(true)
    fullTitle := gCalData["chat_window_title_hint"]
    shortTitle := (StrLen(fullTitle) > 55) ? SubStr(fullTitle, 1, 52) . "..." : fullTitle
    detailLine := (gHealth != "ready" && gHealthDetail != "") ? ("`nStatus [" . gHealth . "]: " . gHealthDetail) : ("`nHealth: " . gHealth)
    ShowTip(
        "Calibration COMPLETE (" . totalSteps . "/" . totalSteps . ", " . copyMode . " copy)!`n"
        . "Locked to: " . shortTitle . " (hwnd " . gCalData["chat_hwnd"] . ")`n"
        . "Saved to state\ahk_calibration.json" . detailLine,
        5500
    )
}

OnRestartHotkey(*) {
    WriteSimpleEvent("restart")
    ShowTip("Restarting agent bridge...", 1000)
    Sleep(150)
    Reload()
}

OnQuitHotkey(*) {
    WriteSimpleEvent("quit")
    ShowTip("Quitting agent bridge...", 1000)
    Sleep(150)
    ExitApp()
}

OnManualCaptureHotkey(*) {
    global gBusy, gCancelCapture, INCOMING_PATH, gConsecFailures
    Critical("On")

    candidate := StripBom(A_Clipboard)
    if (Trim(candidate) = "") {
        ShowTip("Clipboard is empty. Copy the Gemini reply first, then press Ctrl+Alt+M.", 3500)
        return
    }

    if (gBusy)
        gCancelCapture := true

    if !AtomicWriteUtf8Raw(INCOMING_PATH, candidate)
        return

    gConsecFailures := 0
    RefreshHealth(true)
    WriteSimpleEvent("manual_capture")
    warn := InStr(candidate, "{") ? "" : "`nWarning: no '{' found in copied text."
    ShowTip("Manual capture sent (" . StrLen(candidate) . " chars)" . warn, 3500)
}

WriteSimpleEvent(eventName) {
    global EVENT_PATH
    json := '{"event":"' . JsonEscape(eventName) . '","timestamp":"' . FormatTime(, "yyyy-MM-ddTHH:mm:ss") . '"}'
    AtomicWriteUtf8Raw(EVENT_PATH, json)
}

ShowStartupTip() {
    global gCfg, HOTKEY_TRIGGER, HOTKEY_MANUAL, gActiveProfile, gHealth, gHealthDetail
    copyMode := gCfg["copy_mode"]
    stepsLabel := (copyMode = "click") ? "4-step" : "3-step"
    profileLabel := (gActiveProfile != "") ? gActiveProfile : "defaults"
    targetLabel := gCfg["chat_hwnd"] ? ("hwnd " . gCfg["chat_hwnd"]) : "uncalibrated"
    detailLine := (gHealthDetail != "") ? ("`n" . gHealthDetail) : ""
    ShowTip(
        "Agent bridge [" . gHealth . "] | profile: " . profileLabel . " (" . copyMode . " copy | " . targetLabel . ")" . detailLine . "`n"
        . "Calibrate (" . stepsLabel . "): Ctrl+Alt+C | Trigger: " . HOTKEY_TRIGGER . " | Manual: " . HOTKEY_MANUAL,
        5000
    )
}

; ============================================================
; STATUS POLLER
; ============================================================
PollStatus() {
    global gBusy, gLastCmdId, gLastState, gLastTurn, gCfg, gLastHealthCheck, STATUS_PATH
    if (gBusy)
        return
    if (A_TickCount - gLastHealthCheck >= 2000) {
        gLastHealthCheck := A_TickCount
        RefreshHealth(false)
    }
    if !FileExist(STATUS_PATH)
        return

    try {
        raw := FileRead(STATUS_PATH, "UTF-8")
        if (Trim(raw) = "")
            return
        st := JsonParse(raw)
        if !(st is Map)
            return
    } catch {
        return
    }

    if (st.Get("source", "") != "python")
        return

    cmdId := Integer(st.Get("command_id", 0))
    if (cmdId <= gLastCmdId)
        return

    gLastCmdId := cmdId
    gLastState := st.Get("state", "")
    gLastTurn := Integer(st.Get("turn", 0))
    cmd := st.Get("command", "")
    msg := st.Get("message", "")

    if (cmd = "notify") {
        if (msg != "")
            ShowTip(msg, 5000)
        return
    }

    if (cmd = "quit_ahk") {
        ShowTip(msg != "" ? msg : "Agent finished. Closing bridge.", 2500)
        Sleep(400)
        ExitApp()
    }

    if (cmd = "send_and_capture") {
        gBusy := true
        SetTimer(PollStatus, 0)
        try {
            HandleSendAndCapture(cmdId, st.Get("state", "process"), Integer(st.Get("turn", 0)))
        } finally {
            gBusy := false
            gLastHealthCheck := A_TickCount
            SetTimer(PollStatus, gCfg["poll_interval_ms"])
        }
    }
}

; ============================================================
; SEND OUTGOING.TXT & CAPTURE INCOMING.JSON
; ============================================================
HandleSendAndCapture(cmdId, stateName, turnNum) {
    global gCfg, gCancelCapture, OUTGOING_PATH, INCOMING_PATH, gHealth, gHealthDetail, gConsecFailures, gProfileError
    gCancelCapture := false

    if (gProfileError != "") {
        FailCapture(stateName, turnNum, cmdId, gProfileError, "needs_attention")
        return
    }
    if (gCfg["chat_input_x"] = 0 && gCfg["chat_input_y"] = 0) {
        FailCapture(stateName, turnNum, cmdId, "Not calibrated. Run Ctrl+Alt+C first.", "uncalibrated")
        return
    }
    if (gCfg["copy_mode"] = "click" && gCfg["copy_btn_x"] = 0 && gCfg["copy_btn_y"] = 0) {
        FailCapture(stateName, turnNum, cmdId, "Copy button not calibrated. Run Ctrl+Alt+C.", "uncalibrated")
        return
    }
    if !FileExist(OUTGOING_PATH) {
        FailCapture(stateName, turnNum, cmdId, "ipc\outgoing.txt missing.")
        return
    }

    outgoingText := StripBom(FileRead(OUTGOING_PATH, "UTF-8"))
    if (Trim(outgoingText) = "") {
        FailCapture(stateName, turnNum, cmdId, "ipc\outgoing.txt is empty.")
        return
    }

    targetHwnd := ResolveChatHwnd()
    if (!targetHwnd) {
        hint := gCfg["chat_window_title_hint"]
        missMsg := "Chat window not found" . (hint != "" ? " (hint: " . hint . ")" : "") . ". Open it or re-calibrate with Ctrl+Alt+C."
        FailCapture(stateName, turnNum, cmdId, missMsg, "window_missing")
        return
    }

    gHealth := "busy"
    gHealthDetail := "Turn " . turnNum . ": sending outgoing.txt and waiting for reply."
    WriteAhkStatus(stateName, turnNum, "health", cmdId, gHealthDetail, "busy", gHealthDetail)

    oldClip := ClipboardAll()
    try {
        if !ActivateChatWindow(targetHwnd) {
            if (!gCancelCapture) {
                fh := WinExist("ahk_id " . targetHwnd) ? "" : "window_missing"
                FailCapture(stateName, turnNum, cmdId, "Failed to focus chat window.", fh)
            }
            return
        }
        if (gCancelCapture)
            return

        Click(gCfg["chat_input_x"], gCfg["chat_input_y"])
        Sleep(gCfg["click_settle_ms"])
        if (gCancelCapture)
            return

        A_Clipboard := ""
        A_Clipboard := outgoingText
        if !ClipWait(2) {
            if (!gCancelCapture)
                FailCapture(stateName, turnNum, cmdId, "Clipboard failed to load outgoing.txt.")
            return
        }
        if (gCancelCapture)
            return

        Send("^v")
        Sleep(gCfg["paste_settle_ms"])
        if (gCancelCapture)
            return

        if (gCfg["send_method"] = "ctrl_enter") {
		    ; Send("^{Enter}")
            Sleep(300)
            Send("^{Enter}")
		}
        else {
			; Send("^{Enter}")
            Sleep(300)
            Send("{Enter}")
		}

        if !WaitForGenerationDone(targetHwnd) {
            if (!gCancelCapture)
                FailCapture(stateName, turnNum, cmdId, "Timed out waiting for model response to finish.")
            return
        }
        if (gCancelCapture)
            return

        Sleep(gCfg["post_stop_delay_ms"])
        if (gCancelCapture)
            return

        if !ActivateChatWindow(targetHwnd) {
            if (!gCancelCapture) {
                fh := WinExist("ahk_id " . targetHwnd) ? "" : "window_missing"
                FailCapture(stateName, turnNum, cmdId, "Lost chat window focus before copying.", fh)
            }
            return
        }
        if (gCancelCapture)
            return

        ScrollChatToBottom()
        if (gCancelCapture)
            return

        copiedText := ""
        retries := gCfg["copy_retries"]
        Loop retries {
            if (gCancelCapture)
                return
            A_Clipboard := ""
            TriggerCopyAction()
            if (gCancelCapture)
                return
            if (ClipWait(gCfg["clip_wait_sec"])) {
                candidate := StripBom(A_Clipboard)
                if (Trim(candidate) != "") {
                    copiedText := candidate
                    break
                }
            }
            Sleep(300)
        }
        if (gCancelCapture)
            return

        if (Trim(copiedText) = "") {
            if (gCfg["copy_mode"] = "keyboard")
                failMsg := "Keyboard copy (Shift+" . gCfg["copy_focus_key"] . " x" . gCfg["copy_focus_steps"] . " -> " . gCfg["copy_activate_key"] . ") did not populate clipboard."
            else
                failMsg := "Copy button did not populate clipboard."
            FailCapture(stateName, turnNum, cmdId, failMsg)
            return
        }

        Critical("On")
        try {
            if (gCancelCapture)
                return
            if !AtomicWriteUtf8Raw(INCOMING_PATH, copiedText) {
                FailCapture(stateName, turnNum, cmdId, "Failed to write ipc\incoming.json.")
                return
            }
            gConsecFailures := 0
            gHealth := "ready"
            gHealthDetail := "Last capture succeeded."
            WriteAhkStatus(stateName, turnNum, "capture_done", cmdId, "Captured response.", "ready", gHealthDetail)
        } finally {
            Critical("Off")
        }
    } finally {
        if (!gCancelCapture)
            A_Clipboard := oldClip
    }
}

ResolveChatHwnd() {
    global gCfg
    hwnd := gCfg["chat_hwnd"]
    if (hwnd && WinExist("ahk_id " . hwnd))
        return hwnd
    hint := gCfg["chat_window_title_hint"]
    if (hint != "") {
        prevMode := A_TitleMatchMode
        SetTitleMatchMode(2)
        found := WinExist(hint)
        SetTitleMatchMode(prevMode)
        if (found)
            return found
    }
    return 0
}

ActivateChatWindow(hwnd) {
    global gCfg
    WinActivate("ahk_id " . hwnd)
    if !WinWaitActive("ahk_id " . hwnd, , 3)
        return false
    Sleep(gCfg["click_settle_ms"])
    return true
}

ScrollChatToBottom() {
    global gCfg, gCancelCapture
    if (gCancelCapture)
        return
    sx := Integer(gCfg["scroll_click_x"])
    sy := Integer(gCfg["scroll_click_y"])
    if (sx = 0 && sy = 0) {
        sx := Max(10, Integer(gCfg["chat_input_x"]))
        sy := Max(10, Integer(gCfg["chat_input_y"]) - 220)
    }

    Click(sx, sy)
    Sleep(gCfg["click_settle_ms"])
    if (gCancelCapture)
        return

    endKey := Trim(StrReplace(StrReplace(String(gCfg["scroll_end_key"]), "{", ""), "}", ""))
    if (endKey = "")
        endKey := "End"
    Send("{" . endKey . "}")
    Sleep(gCfg["scroll_settle_ms"])
}

TriggerCopyAction() {
    global gCfg, gCancelCapture
    if (gCancelCapture)
        return

    if (gCfg["copy_mode"] != "keyboard") {
        Click(gCfg["copy_btn_x"], gCfg["copy_btn_y"])
        return
    }

    if (gCfg["copy_anchor"] = "scroll_area") {
        ax := Integer(gCfg["scroll_click_x"])
        ay := Integer(gCfg["scroll_click_y"])
        if (ax = 0 && ay = 0) {
            ax := Integer(gCfg["chat_input_x"])
            ay := Integer(gCfg["chat_input_y"])
        }
    } else {
        ax := Integer(gCfg["chat_input_x"])
        ay := Integer(gCfg["chat_input_y"])
    }

    focusKey := Trim(StrReplace(StrReplace(String(gCfg["copy_focus_key"]), "{", ""), "}", ""))
    if (focusKey = "")
        focusKey := "Tab"

    activateKey := Trim(StrReplace(StrReplace(String(gCfg["copy_activate_key"]), "{", ""), "}", ""))
    if (activateKey = "")
        activateKey := "Enter"

    steps := Max(1, Integer(gCfg["copy_focus_steps"]))
    stepDelay := Max(0, Integer(gCfg["copy_focus_step_delay_ms"]))
    activateDelay := Max(0, Integer(gCfg["copy_activate_delay_ms"]))

    Click(ax, ay)
    Sleep(gCfg["click_settle_ms"])
    if (gCancelCapture)
        return

    SetKeyDelay(0, 40)
    SendEvent("{Shift down}")
    try {
        Loop steps {
            if (gCancelCapture)
                return
            Sleep(stepDelay)
            if (gCancelCapture)
                return
            SendEvent("{Blind}{" . focusKey . "}")
        }
    } finally {
        SendEvent("{Shift up}")
    }

    if (gCancelCapture)
        return
    Sleep(activateDelay)
    if (gCancelCapture)
        return
    SendEvent("{" . activateKey . "}")
}

WaitForGenerationDone(hwnd) {
    global gCfg, gCancelCapture
    mode := gCfg["stop_detect_mode"]
    sx := gCfg["stop_btn_x"]
    sy := gCfg["stop_btn_y"]
    tol := gCfg["color_tolerance"]
    idleCol := gCfg["stop_btn_idle_color"]
    activeCol := gCfg["stop_btn_active_color"]

    if (mode = "fixed_delay" || (idleCol = "" && activeCol = "")) {
        Sleep(5000)
        return true
    }

    if (WinExist("A") != hwnd)
        ActivateChatWindow(hwnd)

    startAppearDeadline := A_TickCount + gCfg["start_appear_timeout_ms"]
    responseDeadline := A_TickCount + gCfg["response_timeout_ms"]

    started := false
    while (A_TickCount < startAppearDeadline) {
        if (gCancelCapture)
            return false

        if (WinExist("A") = hwnd) {
            cur := PixelGetColor(sx, sy)
            if (mode = "not_active" && activeCol != "") {
                if (ColorMatches(cur, activeCol, tol)) {
                    started := true
                    break
                }
            } else if (idleCol != "") {
                if (!ColorMatches(cur, idleCol, tol)) {
                    started := true
                    break
                }
            }
        }
        Sleep(100)
    }

    if (!started)
        return true

    while (A_TickCount < responseDeadline) {
        if (gCancelCapture)
            return false

        if (WinExist("A") = hwnd) {
            cur := PixelGetColor(sx, sy)
            if (mode = "not_active" && activeCol != "") {
                if (!ColorMatches(cur, activeCol, tol))
                    return true
            } else if (idleCol != "") {
                if (ColorMatches(cur, idleCol, tol))
                    return true
            }
        }
        Sleep(150)
    }
    return false
}

ColorMatches(hexA, hexB, tol) {
    try {
        a := Integer(hexA)
        b := Integer(hexB)
    } catch {
        return false
    }
    rA := (a >> 16) & 0xFF, gA := (a >> 8) & 0xFF, bA := a & 0xFF
    rB := (b >> 16) & 0xFF, gB := (b >> 8) & 0xFF, bB := b & 0xFF
    return (Abs(rA - rB) <= tol) && (Abs(gA - gB) <= tol) && (Abs(bA - bB) <= tol)
}

RefreshHealth(forceWrite := false) {
    global gCfg, gHealth, gHealthDetail, gConsecFailures, gProfileError, gBusy, gLastCmdId, gLastState, gLastTurn
    if (gBusy)
        return
    threshold := Max(1, Integer(gCfg.Get("needs_attention_failures", 2)))
    newHealth := "ready"
    newDetail := ""

    if (gProfileError != "") {
        newHealth := "needs_attention"
        newDetail := gProfileError
    } else if (gCfg["chat_input_x"] = 0 && gCfg["chat_input_y"] = 0) {
        newHealth := "uncalibrated"
        newDetail := "Chat input not calibrated. Press Ctrl+Alt+C over the target chat window."
    } else if (gCfg["copy_mode"] = "click" && gCfg["copy_btn_x"] = 0 && gCfg["copy_btn_y"] = 0) {
        newHealth := "uncalibrated"
        newDetail := "Copy button not calibrated for click mode. Press Ctrl+Alt+C."
    } else if (!ResolveChatHwnd()) {
        newHealth := "window_missing"
        hint := gCfg["chat_window_title_hint"]
        newDetail := "Target chat window not found" . (hint != "" ? " (hint: " . hint . ")" : "") . ". Open it or press Ctrl+Alt+C."
    } else if (gConsecFailures >= threshold) {
        newHealth := "needs_attention"
        newDetail := (gHealth = "needs_attention" && gHealthDetail != "")
            ? gHealthDetail
            : (gConsecFailures . " consecutive capture failures. Check chat tab, Ctrl+Alt+C to recalibrate, or Ctrl+Alt+M to rescue.")
    } else {
        newHealth := "ready"
        newDetail := (gHealth = "ready" && gHealthDetail != "") ? gHealthDetail : "Target window detected."
    }

    stateChanged := (newHealth != gHealth)
    gHealth := newHealth
    gHealthDetail := newDetail
    if (forceWrite || stateChanged) {
        WriteAhkStatus(gLastState, gLastTurn, "health", gLastCmdId, newDetail, newHealth, newDetail)
        if (!forceWrite && stateChanged && (newHealth = "window_missing" || newHealth = "uncalibrated" || newHealth = "needs_attention"))
            ShowTip("Bridge health [" . newHealth . "]: " . newDetail, 4500)
    }
}

FailCapture(stateName, turnNum, cmdId, msg, forcedHealth := "") {
    global gCfg, gHealth, gHealthDetail, gConsecFailures
    threshold := Max(1, Integer(gCfg.Get("needs_attention_failures", 2)))
    if (forcedHealth = "uncalibrated" || forcedHealth = "window_missing") {
        gHealth := forcedHealth
        gHealthDetail := msg
        ShowTip("Capture failed [" . gHealth . "]: " . msg, 5500)
    } else if (forcedHealth = "needs_attention") {
        gHealth := "needs_attention"
        gHealthDetail := msg
        ShowTip("Bridge NEEDS ATTENTION: " . msg, 6500)
    } else {
        gConsecFailures += 1
        if (gConsecFailures >= threshold) {
            gHealth := "needs_attention"
            gHealthDetail := gConsecFailures . " consecutive capture failures (last: " . msg . "). Check chat tab or press Ctrl+Alt+M."
            ShowTip("Bridge NEEDS ATTENTION [" . gConsecFailures . " failures]: " . msg . "`nCheck chat tab, Ctrl+Alt+C to recalibrate, or Ctrl+Alt+M to rescue.", 6500)
        } else {
            gHealth := "ready"
            gHealthDetail := "Capture failure " . gConsecFailures . "/" . threshold . ": " . msg
            ShowTip("Capture failed (" . gConsecFailures . "/" . threshold . "): " . msg, 5000)
        }
    }
    WriteAhkStatus(stateName, turnNum, "capture_failed", cmdId, msg, gHealth, gHealthDetail)
}

WriteAhkStatus(stateName, turnNum, cmd, cmdId, msg, health := "", healthDetail := "") {
    global STATUS_PATH, gHealth, gHealthDetail, gConsecFailures
    useHealth := (health != "") ? health : gHealth
    useDetail := (healthDetail != "") ? healthDetail : gHealthDetail
    json := '{'
        . '"state":"' . JsonEscape(stateName) . '",'
        . '"turn":' . Integer(turnNum) . ','
        . '"command":"' . JsonEscape(cmd) . '",'
        . '"command_id":' . Integer(cmdId) . ','
        . '"message":"' . JsonEscape(msg) . '",'
        . '"health":"' . JsonEscape(useHealth) . '",'
        . '"health_detail":"' . JsonEscape(useDetail) . '",'
        . '"consecutive_failures":' . Integer(gConsecFailures) . ','
        . '"updated_at":"' . FormatTime(, "yyyy-MM-ddTHH:mm:ss") . '",'
        . '"source":"ahk"'
        . '}'
    AtomicWriteUtf8Raw(STATUS_PATH, json)
}

; ============================================================
; CONFIG, PROFILE & CALIBRATION LOADING
; ============================================================
ApplyProfile(rawName) {
    global gCfg, PROFILES_DIR, gActiveProfile, gProfileError
    clean := Trim(String(rawName))
    if (StrLen(clean) > 5 && StrLower(SubStr(clean, -5)) = ".json")
        clean := SubStr(clean, 1, StrLen(clean) - 5)
    if (clean = "" || InStr(clean, "/") || InStr(clean, "\") || InStr(clean, "..") || InStr(clean, ":")) {
        gProfileError := "Invalid profile name in settings.json: " . rawName
        ShowTip(gProfileError, 6000)
        return false
    }
    profPath := PROFILES_DIR . "\" . clean . ".json"
    if !FileExist(profPath) {
        gProfileError := "Profile file not found: ahk\profiles\" . clean . ".json"
        ShowTip(gProfileError, 6000)
        return false
    }
    try {
        prof := JsonParse(FileRead(profPath, "UTF-8"))
        if !(prof is Map) {
            gProfileError := "Profile is not a JSON object: " . clean . ".json"
            ShowTip(gProfileError, 6000)
            return false
        }
        for k, v in prof {
            if (k = "name" || k = "description" || k = "browser" || k = "site" || k = "notes")
                continue
            gCfg[k] := v
        }
        gActiveProfile := clean
        return true
    } catch as err {
        gProfileError := "Profile JSON error (" . clean . ".json): " . err.Message
        ShowTip(gProfileError, 6000)
        return false
    }
}

LoadConfig() {
    global gCfg, SETTINGS_PATH, CAL_PATH, gActiveProfile, gProfileError
    gActiveProfile := ""
    gProfileError := ""
    gCfg := Map(
        "poll_interval_ms", 250,
        "keyword_regex", "",
        "capture_selection", false,
        "chat_hwnd", 0,
        "chat_window_title_hint", "Gemini",
        "chat_input_x", 0,
        "chat_input_y", 0,
        "stop_btn_x", 0,
        "stop_btn_y", 0,
        "stop_btn_idle_color", "",
        "stop_btn_active_color", "",
        "stop_detect_mode", "match_idle",
        "color_tolerance", 18,
        "start_appear_timeout_ms", 10000,
        "response_timeout_ms", 180000,
        "post_stop_delay_ms", 250,
        "copy_btn_x", 0,
        "copy_btn_y", 0,
        "copy_mode", "keyboard",
        "copy_anchor", "chat_input",
        "copy_focus_key", "Tab",
        "copy_focus_steps", 3,
        "copy_focus_step_delay_ms", 120,
        "copy_activate_key", "Enter",
        "copy_activate_delay_ms", 120,
        "scroll_click_x", 0,
        "scroll_click_y", 0,
        "scroll_end_key", "End",
        "scroll_settle_ms", 1000,
        "copy_retries", 3,
        "clip_wait_sec", 3.0,
        "send_method", "enter",
        "paste_settle_ms", 150,
        "click_settle_ms", 120,
        "needs_attention_failures", 2
    )

    root := ""
    if FileExist(SETTINGS_PATH) {
        try {
            root := JsonParse(FileRead(SETTINGS_PATH, "UTF-8"))
        } catch as err {
            gProfileError := "settings.json parse error: " . err.Message
            ShowTip(gProfileError, 5500)
            root := ""
        }
    }

    if (root is Map && root.Has("profile")) {
        profName := Trim(String(root["profile"]))
        if (profName != "")
            ApplyProfile(profName)
    }

    if (root is Map && root.Has("enter") && root["enter"] is Map) {
        ent := root["enter"]
        if ent.Has("keyword_regex")
            gCfg["keyword_regex"] := ent["keyword_regex"]
        if ent.Has("capture_selection")
            gCfg["capture_selection"] := ent["capture_selection"]
    }
    if (root is Map && root.Has("orchestrator") && root["orchestrator"] is Map) {
        orch := root["orchestrator"]
        if orch.Has("needs_attention_failures")
            gCfg["needs_attention_failures"] := Max(1, Integer(orch["needs_attention_failures"]))
    }
    if (root is Map && root.Has("ahk") && root["ahk"] is Map) {
        for k, v in root["ahk"]
            gCfg[k] := v
    }

    if FileExist(CAL_PATH) {
        try {
            cal := JsonParse(FileRead(CAL_PATH, "UTF-8"))
            if (cal is Map) {
                for k, v in cal {
                    if ((k = "scroll_click_x" || k = "scroll_click_y") && Integer(v) = 0 && Integer(gCfg.Get(k, 0)) != 0)
                        continue
                    gCfg[k] := v
                }
            }
        } catch as err {
            ShowTip("ahk_calibration.json error: " . err.Message, 6000)
        }
    }

    gCfg["copy_mode"] := (StrLower(Trim(String(gCfg.Get("copy_mode", "keyboard")))) = "click") ? "click" : "keyboard"
}

SaveCalibration(path, data) {
    json := '{'
        . '"chat_hwnd":' . Integer(data["chat_hwnd"]) . ','
        . '"chat_window_title_hint":"' . JsonEscape(data["chat_window_title_hint"]) . '",'
        . '"chat_input_x":' . Integer(data["chat_input_x"]) . ','
        . '"chat_input_y":' . Integer(data["chat_input_y"]) . ','
        . '"stop_btn_x":' . Integer(data["stop_btn_x"]) . ','
        . '"stop_btn_y":' . Integer(data["stop_btn_y"]) . ','
        . '"stop_btn_idle_color":"' . JsonEscape(data["stop_btn_idle_color"]) . '",'
        . '"scroll_click_x":' . Integer(data.Get("scroll_click_x", 0)) . ','
        . '"scroll_click_y":' . Integer(data.Get("scroll_click_y", 0)) . ','
        . '"copy_btn_x":' . Integer(data.Get("copy_btn_x", 0)) . ','
        . '"copy_btn_y":' . Integer(data.Get("copy_btn_y", 0))
        . '}'
    AtomicWriteUtf8Raw(path, json)
}

SyncInitialCommandId() {
    global gLastCmdId, STATUS_PATH
    if !FileExist(STATUS_PATH)
        return
    try {
        st := JsonParse(FileRead(STATUS_PATH, "UTF-8"))
        if (st is Map && st.Has("command_id"))
            gLastCmdId := Integer(st["command_id"])
    } catch {
        gLastCmdId := 0
    }
}

; ============================================================
; UTILITIES (UTF-8-RAW ATOMIC I/O + MINIMAL JSON)
; ============================================================
StripBom(str) {
    return StrReplace(str, Chr(0xFEFF), "")
}

ShowTip(text, ms := 2500) {
    static clearTip := () => ToolTip()
    SetTimer(clearTip, 0)
    ToolTip(text)
    if (ms > 0)
        SetTimer(clearTip, -ms)
}

AtomicWriteUtf8Raw(path, content) {
    SplitPath(path, , &dir)
    if (dir != "" && !DirExist(dir))
        DirCreate(dir)
    tmp := path . ".tmp"
    wroteTmp := false
    Loop 12 {
        try {
            f := FileOpen(tmp, "w", "UTF-8-RAW")
            f.Write(StripBom(content))
            f.Close()
            wroteTmp := true
            break
        } catch {
            Sleep(25)
        }
    }
    if (!wroteTmp) {
        ShowTip("Failed to write temp file: " . tmp, 5000)
        return false
    }
    Loop 12 {
        try {
            FileMove(tmp, path, 1)
            return true
        } catch {
            Sleep(25)
        }
    }
    ShowTip("Failed to write file: " . path, 5000)
    return false
}

JsonEscape(str) {
    str := StripBom(String(str))
    str := StrReplace(str, "\", "\\")
    str := StrReplace(str, '"', '\"')
    str := StrReplace(str, "`r", "\r")
    str := StrReplace(str, "`n", "\n")
    str := StrReplace(str, "`t", "\t")
    out := ""
    Loop Parse str {
        if (Ord(A_LoopField) >= 0x20)
            out .= A_LoopField
    }
    return out
}

JsonParse(text) {
    len := StrLen(text)
    pos := 1
    SkipWs()
    if (pos > len)
        throw ValueError("Empty JSON input")
    return ParseValue()

    SkipWs() {
        while (pos <= len) {
            ch := SubStr(text, pos, 1)
            if (ch = " " || ch = "`t" || ch = "`r" || ch = "`n" || Ord(ch) = 0xFEFF)
                pos++
            else
                break
        }
    }

    ParseValue() {
        SkipWs()
        if (pos > len)
            throw ValueError("Unexpected end of JSON")
        ch := SubStr(text, pos, 1)
        if (ch = "{")
            return ParseObject()
        if (ch = "[")
            return ParseArray()
        if (ch = '"')
            return ParseString()
        if (ch = "t" && SubStr(text, pos, 4) == "true") {
            pos += 4
            return true
        }
        if (ch = "f" && SubStr(text, pos, 5) == "false") {
            pos += 5
            return false
        }
        if (ch = "n" && SubStr(text, pos, 4) == "null") {
            pos += 4
            return ""
        }
        return ParseNumber()
    }

    ParseObject() {
        obj := Map()
        pos++
        SkipWs()
        if (pos <= len && SubStr(text, pos, 1) = "}") {
            pos++
            return obj
        }
        loop {
            SkipWs()
            if (SubStr(text, pos, 1) != '"')
                throw ValueError("Expected key string at pos " . pos)
            key := ParseString()
            SkipWs()
            if (SubStr(text, pos, 1) != ":")
                throw ValueError("Expected ':' at pos " . pos)
            pos++
            obj[key] := ParseValue()
            SkipWs()
            ch := SubStr(text, pos, 1)
            if (ch = "}") {
                pos++
                return obj
            }
            if (ch != ",")
                throw ValueError("Expected ',' or '}' at pos " . pos)
            pos++
        }
    }

    ParseArray() {
        arr := []
        pos++
        SkipWs()
        if (pos <= len && SubStr(text, pos, 1) = "]") {
            pos++
            return arr
        }
        loop {
            arr.Push(ParseValue())
            SkipWs()
            ch := SubStr(text, pos, 1)
            if (ch = "]") {
                pos++
                return arr
            }
            if (ch != ",")
                throw ValueError("Expected ',' or ']' at pos " . pos)
            pos++
        }
    }

    ParseString() {
        pos++
        out := ""
        while (pos <= len) {
            ch := SubStr(text, pos, 1)
            if (ch = '"') {
                pos++
                return out
            }
            if (ch = "\") {
                pos++
                if (pos > len)
                    throw ValueError("Unterminated escape")
                esc := SubStr(text, pos, 1)
                switch esc, true {
                    case '"': out .= '"'
                    case "\": out .= "\"
                    case "/": out .= "/"
                    case "b": out .= Chr(8)
                    case "f": out .= Chr(12)
                    case "n": out .= "`n"
                    case "r": out .= "`r"
                    case "t": out .= "`t"
                    case "u":
                        hex := SubStr(text, pos + 1, 4)
                        if (StrLen(hex) != 4)
                            throw ValueError("Invalid unicode escape")
                        out .= Chr(Integer("0x" . hex))
                        pos += 4
                    default:
                        throw ValueError("Unknown escape: \" . esc)
                }
                pos++
            } else {
                out .= ch
                pos++
            }
        }
        throw ValueError("Unterminated string")
    }

    ParseNumber() {
        rest := SubStr(text, pos)
        if !RegExMatch(rest, "^-?\d+(\.\d+)?([eE][+-]?\d+)?", &m)
            throw ValueError("Invalid number at pos " . pos)
        numStr := m[0]
        pos += StrLen(numStr)
        if (InStr(numStr, ".") || InStr(numStr, "e") || InStr(numStr, "E"))
            return Float(numStr)
        return Integer(numStr)
    }
}
