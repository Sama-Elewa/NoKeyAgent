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
HOTKEY_CALIBRATE := "^!c"   ; Ctrl+Alt+C  -> Dynamic calibrator (chat input + idle Stop/Send + click_point steps)
HOTKEY_RESTART   := "^!r"   ; Ctrl+Alt+R  -> Safety restart (signals Python + reloads AHK)
HOTKEY_QUIT      := "^!q"   ; Ctrl+Alt+Q  -> Safety quit (signals Python + exits AHK)

; ============================================================
; PATHS (auto-resolved relative to parent of ahk\)
; ============================================================
BASE_DIR := ""
SplitPath(A_ScriptDir, , &BASE_DIR)
SETTINGS_PATH       := BASE_DIR . "\config\settings.json"
PROFILES_DIR        := BASE_DIR . "\ahk\profiles"
CAL_PATH            := BASE_DIR . "\state\ahk_calibration.json"
RUNTIME_CONFIG_PATH := BASE_DIR . "\state\ahk_runtime.json"
IPC_DIR             := BASE_DIR . "\ipc"
OUTGOING_PATH       := IPC_DIR . "\outgoing.txt"
INCOMING_PATH       := IPC_DIR . "\incoming.json"
STATUS_PATH         := IPC_DIR . "\status.json"
EVENT_PATH          := IPC_DIR . "\ahk_event.json"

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
global gActiveModelId := ""
global gCalReadPath := ""
global gCalWritePath := ""
global gCopySteps := []
global gCalSteps := []
global gStepCoords := Map()
global gFocusInputBeforeCopy := true
global gCopyStepsSummary := ""
global gProfileError := ""
global gHealth := "uncalibrated"
global gHealthDetail := ""
global gConsecFailures := 0
global gLastHealthCheck := 0
global gGuiMode := false
global gSuppressTooltips := false
global gRuntimeConfigMtime := ""
global gNoticeSeq := 0
global gLastNoticeId := 0
global gLastNoticeText := ""
global gLastNoticeTs := ""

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
    global gCalStep, gCalData, gCfg, gCalSteps, gCalWritePath, gCalReadPath, CAL_PATH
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

    totalSteps := 2 + gCalSteps.Length
    windowChanged := (gCalStep > 0 && gCalData.Has("chat_hwnd") && Integer(hoverHwnd) != Integer(gCalData["chat_hwnd"]))

    if (gCalStep = 0 || windowChanged) {
        winTitle := WinGetTitle("ahk_id " . hoverHwnd)
        targetPath := (gCalWritePath != "") ? gCalWritePath : CAL_PATH
        seedPath := FileExist(targetPath) ? targetPath : gCalReadPath
        gCalData := Map()
        if (seedPath != "" && FileExist(seedPath)) {
            try {
                existing := JsonParse(FileRead(seedPath, "UTF-8"))
                if (existing is Map) {
                    for k, v in existing {
                        if (k = "step_coords")
                            continue
                        gCalData[k] := v
                    }
                }
            } catch {
                ; Start fresh if existing calibration JSON is unreadable
            }
        }
        gCalData["step_coords"] := Map()
        gCalData["chat_hwnd"] := Integer(hoverHwnd)
        gCalData["chat_window_title_hint"] := winTitle
        gCalData["chat_input_x"] := Integer(cx)
        gCalData["chat_input_y"] := Integer(cy)
        gCalStep := 1
        prefix := windowChanged ? "Window changed - restarted calibration.`n" : ""
        ShowTip(
            prefix
            . "Step 1/" . totalSteps . " saved (Chat Input: " . cx . "," . cy . " | hwnd " . hoverHwnd . ").`n"
            . "Step 2/" . totalSteps . ": Ensure model is IDLE, hover over the Stop/Send pixel, and press Ctrl+Alt+C.",
            Integer(gCfg.Get("calibration_tip_ms", 20)),
            true
        )
        return
    }

    if (gCalStep = 1) {
        col := PixelGetColor(cx, cy)
        gCalData["stop_btn_x"] := Integer(cx)
        gCalData["stop_btn_y"] := Integer(cy)
        gCalData["stop_btn_idle_color"] := col
        if !gCalData.Has("copy_btn_x")
            gCalData["copy_btn_x"] := Integer(gCfg.Get("copy_btn_x", 0))
        if !gCalData.Has("copy_btn_y")
            gCalData["copy_btn_y"] := Integer(gCfg.Get("copy_btn_y", 0))
        if (gCalSteps.Length = 0) {
            gCalStep := 0
            FinishCalibration(totalSteps)
            return
        }
        gCalStep := 2
        nextStep := gCalSteps[1]
        ShowTip(
            "Step 2/" . totalSteps . " saved (Stop/Send: " . cx . "," . cy . " | " . col . ").`n"
            . "Step 3/" . totalSteps . ": Hover over `"" . nextStep["label"] . "`" and press Ctrl+Alt+C",
            Integer(gCfg.Get("calibration_tip_ms", 20)),
            true
        )
        return
    }

    idx := gCalStep - 1
    if (idx < 1 || idx > gCalSteps.Length) {
        gCalStep := 0
        ShowTip("Calibration step state reset. Press Ctrl+Alt+C to start at Step 1.", 4000)
        return
    }
    curStep := gCalSteps[idx]
    sid := curStep["id"]
    slbl := curStep["label"]
    if (!gCalData.Has("step_coords") || !(gCalData["step_coords"] is Map))
        gCalData["step_coords"] := Map()
    gCalData["step_coords"][sid] := Map("x", Integer(cx), "y", Integer(cy))
    if (sid = "copy_button") {
        gCalData["copy_btn_x"] := Integer(cx)
        gCalData["copy_btn_y"] := Integer(cy)
    }
    stepNum := idx + 2
    if (idx < gCalSteps.Length) {
        gCalStep += 1
        nextStep := gCalSteps[idx + 1]
        nextNum := gCalStep + 1
        ShowTip(
            "Step " . stepNum . "/" . totalSteps . " saved (" . slbl . ": " . cx . "," . cy . ").`n"
            . "Step " . nextNum . "/" . totalSteps . ": Hover over `"" . nextStep["label"] . "`" and press Ctrl+Alt+C",
            Integer(gCfg.Get("calibration_tip_ms", 20)),
            true
        )
        return
    }
    gCalStep := 0
    FinishCalibration(totalSteps)
}

FinishCalibration(totalSteps) {
    global gCalData, gCalWritePath, CAL_PATH, gConsecFailures, gHealth, gHealthDetail, gActiveModelId, gCopyStepsSummary
    targetPath := (gCalWritePath != "") ? gCalWritePath : CAL_PATH
    SaveCalibration(targetPath, gCalData)
    gConsecFailures := 0
    LoadConfig()
    RefreshHealth(true)
    fullTitle := gCalData.Get("chat_window_title_hint", "")
    shortTitle := (StrLen(fullTitle) > 55) ? SubStr(fullTitle, 1, 52) . "..." : fullTitle
    relPath := DisplayRelPath(targetPath)
    modelLabel := (gActiveModelId != "") ? gActiveModelId : "defaults"
    detailLine := (gHealth != "ready" && gHealthDetail != "") ? ("`nStatus [" . gHealth . "]: " . gHealthDetail) : ("`nHealth: " . gHealth)
    ShowTip(
        "Calibration COMPLETE (" . totalSteps . "/" . totalSteps . " | model: " . modelLabel . ")!`n"
        . "Locked to: " . shortTitle . " (hwnd " . gCalData["chat_hwnd"] . ")`n"
        . "Saved to " . relPath . detailLine,
        5500
    )
}

OnRestartHotkey(*) {
    global g_PythonPid, g_AgentRoot
    WriteSimpleEvent("restart")
    ShowTip("Restarting agent bridge...", 1000)
    Sleep(150)
    if (g_PythonPid > 0) {
        flagPath := g_AgentRoot . "\state\ahk_restart.flag"
        if AtomicWriteUtf8Raw(flagPath, String(A_TickCount)) {
            try {
                Run('"' . A_AhkPath . '" /restart "' . A_ScriptFullPath . '" --owner-pid=' . g_PythonPid)
                return
            } catch {
                try FileDelete(flagPath)
            }
        }
    }
    Reload()
}

OnQuitHotkey(*) {
    global g_AgentRoot
    try FileDelete(g_AgentRoot . "\state\ahk_restart.flag")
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
        ShowTip("Clipboard is empty. Copy the AI reply first, then press Ctrl+Alt+M.", 3500)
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
    global gCfg, HOTKEY_TRIGGER, HOTKEY_MANUAL, gActiveModelId, gActiveProfile, gCalSteps, gCalWritePath, CAL_PATH, gHealth, gHealthDetail
    totalSteps := 2 + gCalSteps.Length
    stepsLabel := totalSteps . "-step"
    modelLabel := (gActiveModelId != "") ? gActiveModelId : ((gActiveProfile != "") ? gActiveProfile : "defaults")
    targetLabel := gCfg["chat_hwnd"] ? ("hwnd " . gCfg["chat_hwnd"]) : "uncalibrated"
    calLabel := DisplayRelPath((gCalWritePath != "") ? gCalWritePath : CAL_PATH)
    detailLine := (gHealthDetail != "") ? ("`n" . gHealthDetail) : ""
    ShowTip(
        "Agent bridge [" . gHealth . "] | model: " . modelLabel . " (" . stepsLabel . " | " . targetLabel . ")" . detailLine . "`n"
        . "Cal file: " . calLabel . "`n"
        . "Calibrate (" . stepsLabel . "): Ctrl+Alt+C | Trigger: " . HOTKEY_TRIGGER . " | Manual: " . HOTKEY_MANUAL,
        5500
    )
}

; ============================================================
; STATUS POLLER
; ============================================================
CheckRuntimeConfigReload() {
    global RUNTIME_CONFIG_PATH, gRuntimeConfigMtime, gGuiMode, gSuppressTooltips
    if !FileExist(RUNTIME_CONFIG_PATH)
        return
    try {
        mt := FileGetTime(RUNTIME_CONFIG_PATH, "M")
    } catch {
        return
    }
    if (mt != "" && mt != gRuntimeConfigMtime) {
        LoadConfig()
        if (gSuppressTooltips || gGuiMode)
            ToolTip()
    }
}

PollStatus() {
    global gBusy, gLastCmdId, gLastState, gLastTurn, gCfg, gLastHealthCheck, STATUS_PATH
    global gCalStep, gCalData, gConsecFailures, gActiveModelId, gCopyStepsSummary
    if (gBusy)
        return
    CheckRuntimeConfigReload()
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

    if (cmd = "reload_config") {
        gCalStep := 0
        gCalData := Map()
        gConsecFailures := 0
        LoadConfig()
        SetTimer(PollStatus, gCfg["poll_interval_ms"])
        RefreshHealth(true)
        modelLabel := (gActiveModelId != "") ? gActiveModelId : "defaults"
        ShowTip("Config reloaded (model: " . modelLabel . " | " . gCopyStepsSummary . ")", 3500)
        return
    }

    if (cmd = "test_copy") {
        gBusy := true
        SetTimer(PollStatus, 0)
        try {
            HandleTestCopy(cmdId, st.Get("state", gLastState), Integer(st.Get("turn", gLastTurn)))
        } finally {
            gBusy := false
            gLastHealthCheck := A_TickCount
            SetTimer(PollStatus, gCfg["poll_interval_ms"])
        }
        return
    }

    if (cmd = "send_and_capture" || cmd = "send_only" || cmd = "paste_only") {
        skipCopy := (cmd = "send_only" || cmd = "paste_only")
        skipSend := (cmd = "paste_only")
        gBusy := true
        SetTimer(PollStatus, 0)
        try {
            HandleSendAndCapture(cmdId, st.Get("state", "process"), Integer(st.Get("turn", 0)), skipCopy, skipSend)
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
HandleTestCopy(cmdId, stateName, turnNum) {
    global gCfg, gCancelCapture, gProfileError, gCopyStepsSummary
    gCancelCapture := false
    if (gProfileError != "") {
        WriteTestCopyStatus(cmdId, stateName, turnNum, false, 0, "", gProfileError)
        ShowTip("test_copy failed: " . gProfileError, 5000)
        return
    }
    calErr := ""
    if !CheckCalibrationReady(&calErr) {
        WriteTestCopyStatus(cmdId, stateName, turnNum, false, 0, "", calErr)
        ShowTip("test_copy failed: " . calErr, 5000)
        return
    }
    targetHwnd := ResolveChatHwnd()
    if (!targetHwnd) {
        hint := gCfg["chat_window_title_hint"]
        missMsg := "Chat window not found" . (hint != "" ? " (hint: " . hint . ")" : "") . ". Open it or re-calibrate with Ctrl+Alt+C."
        WriteTestCopyStatus(cmdId, stateName, turnNum, false, 0, "", missMsg)
        ShowTip("test_copy failed: " . missMsg, 5000)
        return
    }
    oldClip := ClipboardAll()
    try {
        if !ActivateChatWindow(targetHwnd) {
            errTxt := gCancelCapture ? "Cancelled." : "Failed to focus chat window."
            WriteTestCopyStatus(cmdId, stateName, turnNum, false, 0, "", errTxt)
            ShowTip("test_copy failed: " . errTxt, 5000)
            return
        }
        copiedText := ""
        lastStepErr := ""
        retries := Max(1, Integer(gCfg.Get("copy_retries", 3)))
        Loop retries {
            if (gCancelCapture) {
                lastStepErr := "Cancelled."
                break
            }
            A_Clipboard := ""
            stepErr := ""
            if !TriggerCopyAction(&stepErr) {
                lastStepErr := stepErr
                break
            }
            if (gCancelCapture) {
                lastStepErr := "Cancelled."
                break
            }
            if (ClipWait(gCfg["clip_wait_sec"])) {
                candidate := StripBom(A_Clipboard)
                if (Trim(candidate) != "") {
                    copiedText := candidate
                    break
                }
            }
            SleepCancelable(300)
        }
        if (Trim(copiedText) = "") {
            failMsg := (lastStepErr != "")
                ? lastStepErr
                : ("Copy steps (" . gCopyStepsSummary . ") did not populate clipboard.")
            WriteTestCopyStatus(cmdId, stateName, turnNum, false, 0, "", failMsg)
            ShowTip("test_copy FAILED: " . failMsg, 5500)
            return
        }
        preview := SubStr(copiedText, 1, 400)
        charCount := StrLen(copiedText)
        WriteTestCopyStatus(cmdId, stateName, turnNum, true, charCount, preview, "")
        ShowTip("test_copy OK (" . charCount . " chars | " . gCopyStepsSummary . ")", 4500)
    } finally {
        if (!gCancelCapture)
            A_Clipboard := oldClip
    }
}

HandleSendAndCapture(cmdId, stateName, turnNum, skipCopy := false, skipSend := false) {
    global gCfg, gCancelCapture, OUTGOING_PATH, INCOMING_PATH, gHealth, gHealthDetail, gConsecFailures, gProfileError
    gCancelCapture := false

    if (gProfileError != "") {
        FailCapture(stateName, turnNum, cmdId, gProfileError, "needs_attention")
        return
    }
    calErr := ""
    if !CheckCalibrationReady(&calErr) {
        FailCapture(stateName, turnNum, cmdId, calErr, "uncalibrated")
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

        if (skipSend) {
            gConsecFailures := 0
            gHealth := "ready"
            gHealthDetail := "Turn " . turnNum . ": pasted outgoing.txt (Semi-manual Mode). Send manually, copy reply, then press Ctrl+Alt+M."
            WriteAhkStatus(stateName, turnNum, "send_done", cmdId, "Pasted outgoing.txt (Semi-manual Mode).", "ready", gHealthDetail)
            return
        }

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

        if (skipCopy) {
            gConsecFailures := 0
            gHealth := "ready"
            gHealthDetail := "Turn " . turnNum . ": sent outgoing.txt (Manual Mode). Waiting for manual copy + Ctrl+Alt+M."
            WriteAhkStatus(stateName, turnNum, "send_done", cmdId, "Sent outgoing.txt (Manual Mode).", "ready", gHealthDetail)
            return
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

        copiedText := ""
        lastStepErr := ""
        retries := Max(1, Integer(gCfg.Get("copy_retries", 3)))
        Loop retries {
            if (gCancelCapture)
                return
            A_Clipboard := ""
            stepErr := ""
            if !TriggerCopyAction(&stepErr) {
                lastStepErr := stepErr
                break
            }
            if (gCancelCapture)
                return
            if (ClipWait(gCfg["clip_wait_sec"])) {
                candidate := StripBom(A_Clipboard)
                if (Trim(candidate) != "") {
                    copiedText := candidate
                    break
                }
            }
            SleepCancelable(300)
        }
        if (gCancelCapture)
            return

        if (Trim(copiedText) = "") {
            failMsg := (lastStepErr != "")
                ? lastStepErr
                : ("Copy steps (" . gCopyStepsSummary . ") did not populate clipboard.")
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

SleepCancelable(ms) {
    global gCancelCapture
    remaining := Max(0, Integer(ms))
    while (remaining > 0) {
        if (gCancelCapture)
            return false
        chunk := Min(50, remaining)
        Sleep(chunk)
        remaining -= chunk
    }
    return !gCancelCapture
}

LookupClickPoint(stepId, &outX, &outY) {
    global gStepCoords, gCfg, gCalSteps
    outX := 0
    outY := 0
    if (gStepCoords is Map && gStepCoords.Has(stepId)) {
        pt := gStepCoords[stepId]
        if (pt is Map) {
            px := Integer(pt.Get("x", 0))
            py := Integer(pt.Get("y", 0))
            if (px != 0 || py != 0) {
                outX := px
                outY := py
                return true
            }
        }
    }
    if (stepId = "copy_button" && gCalSteps.Length <= 1) {
        px := Integer(gCfg.Get("copy_btn_x", 0))
        py := Integer(gCfg.Get("copy_btn_y", 0))
        if (px != 0 || py != 0) {
            outX := px
            outY := py
            return true
        }
    }
    return false
}

BuildSendString(step, &errMsg) {
    errMsg := ""
    stype := StrLower(Trim(String(step.Get("type", ""))))
    seen := Map()
    if (step.Has("modifiers") && step["modifiers"] is Array) {
        for _, m in step["modifiers"] {
            cleanMod := StrLower(Trim(String(m)))
            if (cleanMod = "ctrl" || cleanMod = "shift" || cleanMod = "alt") {
                seen[cleanMod] := true
            } else {
                errMsg := "Invalid modifier '" . String(m) . "' in copy step."
                return ""
            }
        }
    }
    prefix := ""
    if seen.Has("ctrl")
        prefix .= "^"
    if seen.Has("shift")
        prefix .= "+"
    if seen.Has("alt")
        prefix .= "!"

    rawKey := String(step.Get("key", ""))
    if (stype = "key_repeat") {
        lk := StrLower(Trim(rawKey))
        switch lk {
            case "tab": return prefix . "{Tab}"
            case "up": return prefix . "{Up}"
            case "down": return prefix . "{Down}"
            case "left": return prefix . "{Left}"
            case "right": return prefix . "{Right}"
            default:
                errMsg := "Invalid key_repeat key '" . rawKey . "'."
                return ""
        }
    }

    if (StrLen(rawKey) = 1) {
        code := Ord(rawKey)
        if (code >= 65 && code <= 90) {
            errMsg := "Uppercase hotkey key '" . rawKey . "' rejected; use lowercase with 'shift'."
            return ""
        }
        if (code >= 97 && code <= 122)
            return prefix . rawKey
        errMsg := "Invalid single-character hotkey key '" . rawKey . "'."
        return ""
    }
    lk := StrLower(Trim(rawKey))
    switch lk {
        case "enter": return prefix . "{Enter}"
        case "space": return prefix . "{Space}"
        case "escape": return prefix . "{Escape}"
        case "tab": return prefix . "{Tab}"
        default:
            errMsg := "Invalid hotkey key '" . rawKey . "'."
            return ""
    }
}

TriggerCopyAction(&errMsg := "") {
    global gCfg, gCancelCapture, gCopySteps, gFocusInputBeforeCopy
    errMsg := ""
    if (gCancelCapture) {
        errMsg := "Cancelled."
        return false
    }
    if !(gCopySteps is Array) || gCopySteps.Length = 0 {
        errMsg := "No copy_steps configured for active model."
        return false
    }

    if (gFocusInputBeforeCopy) {
        Click(Integer(gCfg["chat_input_x"]), Integer(gCfg["chat_input_y"]))
        if !SleepCancelable(Integer(gCfg.Get("click_settle_ms", 120))) {
            errMsg := "Cancelled."
            return false
        }
    }

    for _, step in gCopySteps {
        if (gCancelCapture) {
            errMsg := "Cancelled."
            return false
        }
        if !(step is Map) {
            errMsg := "Invalid copy_steps entry (expected object)."
            return false
        }
        stype := StrLower(Trim(String(step.Get("type", ""))))
        switch stype {
            case "click_point":
                sid := Trim(String(step.Get("id", "")))
                slbl := Trim(String(step.Get("label", sid)))
                px := 0, py := 0
                if !LookupClickPoint(sid, &px, &py) {
                    errMsg := "Missing coordinates for click_point '" . slbl . "' (" . sid . "). Run Ctrl+Alt+C."
                    return false
                }
                Click(px, py)
                if !SleepCancelable(Integer(gCfg.Get("click_settle_ms", 120))) {
                    errMsg := "Cancelled."
                    return false
                }
            case "wait":
                ms := Max(0, Min(30000, Integer(step.Get("duration_ms", 0))))
                if !SleepCancelable(ms) {
                    errMsg := "Cancelled."
                    return false
                }
            case "key_repeat":
                sendStr := BuildSendString(step, &errMsg)
                if (sendStr = "")
                    return false
                cnt := Max(1, Min(50, Integer(step.Get("count", 1))))
                stepDelay := Max(0, Min(2000, Integer(step.Get("step_delay_ms", 120))))
                Loop cnt {
                    if (gCancelCapture) {
                        errMsg := "Cancelled."
                        return false
                    }
                    Send(sendStr)
                    if (stepDelay > 0 && !SleepCancelable(stepDelay)) {
                        errMsg := "Cancelled."
                        return false
                    }
                }
            case "hotkey":
                sendStr := BuildSendString(step, &errMsg)
                if (sendStr = "")
                    return false
                Send(sendStr)
            default:
                errMsg := "Unsupported copy step type: " . stype
                return false
        }
    }
    return true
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
        return SleepCancelable(Integer(gCfg.Get("fixed_delay_ms", 5000)))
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
    static shownHealthTips := Map()
    if (gBusy)
        return
    threshold := Max(1, Integer(gCfg.Get("needs_attention_failures", 2)))
    newHealth := "ready"
    newDetail := ""

    calErr := ""
    if (gProfileError != "") {
        newHealth := "needs_attention"
        newDetail := gProfileError
    } else if !CheckCalibrationReady(&calErr) {
        newHealth := "uncalibrated"
        newDetail := calErr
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
        if (!forceWrite && stateChanged && (newHealth = "window_missing" || newHealth = "uncalibrated" || newHealth = "needs_attention")) {
            if (!shownHealthTips.Has(newHealth)) {
                shownHealthTips[newHealth] := true
                ShowTip("Bridge health [" . newHealth . "]: " . newDetail, 4500)
            }
        }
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

CheckCalibrationReady(&reason) {
    global gCfg, gCalSteps
    reason := ""
    if (Integer(gCfg.Get("chat_input_x", 0)) = 0 && Integer(gCfg.Get("chat_input_y", 0)) = 0) {
        reason := "Chat input not calibrated. Press Ctrl+Alt+C over the target chat window."
        return false
    }
    if (Integer(gCfg.Get("stop_btn_x", 0)) = 0 && Integer(gCfg.Get("stop_btn_y", 0)) = 0) {
        reason := "Stop/Send pixel not calibrated. Press Ctrl+Alt+C over the target chat window."
        return false
    }
    missing := ""
    for _, cp in gCalSteps {
        sid := cp["id"]
        slbl := cp["label"]
        px := 0, py := 0
        if !LookupClickPoint(sid, &px, &py) {
            missing .= (missing != "" ? ", " : "") . slbl
        }
    }
    if (missing != "") {
        reason := "Incomplete calibration (missing: " . missing . "). Press Ctrl+Alt+C over the target chat window."
        return false
    }
    return true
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

WriteTestCopyStatus(cmdId, stateName, turnNum, ok, charCount, preview, errMsg) {
    global STATUS_PATH, gHealth, gHealthDetail, gConsecFailures
    ts := FormatTime(, "yyyy-MM-ddTHH:mm:ss")
    msg := ok ? ("test_copy succeeded (" . Integer(charCount) . " chars).") : ("test_copy failed: " . errMsg)
    okJson := ok ? "true" : "false"
    json := '{'
        . '"state":"' . JsonEscape(stateName) . '",'
        . '"turn":' . Integer(turnNum) . ','
        . '"command":"test_copy_result",'
        . '"command_id":' . Integer(cmdId) . ','
        . '"message":"' . JsonEscape(msg) . '",'
        . '"health":"' . JsonEscape(gHealth) . '",'
        . '"health_detail":"' . JsonEscape(gHealthDetail) . '",'
        . '"consecutive_failures":' . Integer(gConsecFailures) . ','
        . '"test_copy_result":{'
        . '"ok":' . okJson . ','
        . '"char_count":' . Integer(charCount) . ','
        . '"preview":"' . JsonEscape(SubStr(preview, 1, 400)) . '",'
        . '"error":"' . JsonEscape(errMsg) . '",'
        . '"timestamp":"' . ts . '"'
        . '},'
        . '"updated_at":"' . ts . '",'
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
            if (k = "name" || k = "description" || k = "browser" || k = "site" || k = "notes" || k = "display_name" || k = "model_id" || k = "is_builtin" || k = "has_user_override" || k = "alias_of" || k = "source_path")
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

BooleanVal(v) {
    if (v is Integer)
        return (v != 0)
    if (v is String) {
        s := StrLower(Trim(v))
        if (s = "false" || s = "0" || s = "no" || s = "")
            return false
        return true
    }
    return !!v
}

DisplayRelPath(fullPath) {
    global BASE_DIR
    if (BASE_DIR != "" && InStr(StrLower(fullPath), StrLower(BASE_DIR) . "\") = 1)
        return SubStr(fullPath, StrLen(BASE_DIR) + 2)
    return fullPath
}

ExtractClickPoints(steps) {
    out := []
    if !(steps is Array)
        return out
    for _, step in steps {
        if !(step is Map)
            continue
        if (StrLower(Trim(String(step.Get("type", "")))) = "click_point") {
            sid := Trim(String(step.Get("id", "")))
            lbl := Trim(String(step.Get("label", sid)))
            if (lbl = "")
                lbl := sid
            if (sid != "")
                out.Push(Map("id", sid, "label", lbl))
        }
    }
    return out
}

BuildLegacyCopySteps(cfg) {
    mode := StrLower(Trim(String(cfg.Get("copy_mode", "keyboard"))))
    if (mode = "click") {
        return [Map("type", "click_point", "id", "copy_button", "label", "Copy button")]
    }
    focusKey := Trim(StrReplace(StrReplace(String(cfg.Get("copy_focus_key", "Tab")), "{", ""), "}", ""))
    if (focusKey = "")
        focusKey := "Tab"
    actKey := Trim(StrReplace(StrReplace(String(cfg.Get("copy_activate_key", "Enter")), "{", ""), "}", ""))
    if (actKey = "")
        actKey := "Enter"
    steps := Max(1, Min(50, Integer(cfg.Get("copy_focus_steps", 3))))
    delayMs := Max(0, Min(2000, Integer(cfg.Get("copy_focus_step_delay_ms", 120))))
    return [
        Map("type", "key_repeat", "modifiers", ["shift"], "key", focusKey, "count", steps, "step_delay_ms", delayMs),
        Map("type", "hotkey", "modifiers", [], "key", actKey)
    ]
}

FormatCopyStepsSummary(steps) {
    if !(steps is Array) || steps.Length = 0
        return "(none)"
    out := ""
    for _, step in steps {
        if !(step is Map)
            continue
        stype := StrLower(Trim(String(step.Get("type", ""))))
        part := ""
        switch stype {
            case "click_point":
                lbl := String(step.Get("label", step.Get("id", "point")))
                part := "Click '" . lbl . "'"
            case "wait":
                part := "Wait " . Integer(step.Get("duration_ms", 0)) . "ms"
            case "key_repeat", "hotkey":
                mods := ""
                if (step.Has("modifiers") && step["modifiers"] is Array) {
                    seen := Map()
                    for _, m in step["modifiers"] {
                        seen[StrLower(Trim(String(m)))] := true
                    }
                    if seen.Has("ctrl")
                        mods .= "Ctrl+"
                    if seen.Has("shift")
                        mods .= "Shift+"
                    if seen.Has("alt")
                        mods .= "Alt+"
                }
                k := String(step.Get("key", ""))
                if (StrLen(k) = 1)
                    k := StrUpper(k)
                part := mods . k
                if (stype = "key_repeat")
                    part .= " x" . Integer(step.Get("count", 1))
        }
        if (part != "")
            out .= (out != "" ? " -> " : "") . part
    }
    return (out != "") ? out : "(none)"
}

LoadConfig() {
    global gCfg, SETTINGS_PATH, CAL_PATH, RUNTIME_CONFIG_PATH, gActiveProfile, gActiveModelId, gProfileError
    global gCalReadPath, gCalWritePath, gCopySteps, gCalSteps, gStepCoords, gFocusInputBeforeCopy, gCopyStepsSummary
    gActiveProfile := ""
    gActiveModelId := ""
    gProfileError := ""
    gCalReadPath := CAL_PATH
    gCalWritePath := CAL_PATH
    gCopySteps := []
    gCalSteps := []
    gStepCoords := Map()
    gFocusInputBeforeCopy := true
    gCopyStepsSummary := ""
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
        "fixed_delay_ms", 5000,
        "calibration_tip_ms", 20,
        "post_stop_delay_ms", 250,
        "copy_btn_x", 0,
        "copy_btn_y", 0,
        "copy_mode", "keyboard",
        "copy_focus_key", "Tab",
        "copy_focus_steps", 3,
        "copy_focus_step_delay_ms", 120,
        "copy_activate_key", "Enter",
        "copy_activate_delay_ms", 120,
        "copy_retries", 3,
        "clip_wait_sec", 3.0,
        "send_method", "enter",
        "focus_input_before_copy", true,
        "paste_settle_ms", 150,
        "click_settle_ms", 120,
        "needs_attention_failures", 2
    )

    loadedFromRuntime := false
    if FileExist(RUNTIME_CONFIG_PATH) {
        try {
            rt := JsonParse(FileRead(RUNTIME_CONFIG_PATH, "UTF-8"))
            if (rt is Map) {
                loadedFromRuntime := true
                if rt.Has("model_id") {
                    gActiveModelId := Trim(String(rt["model_id"]))
                    gActiveProfile := gActiveModelId
                }
                if rt.Has("calibration_read_path") && Trim(String(rt["calibration_read_path"])) != ""
                    gCalReadPath := Trim(String(rt["calibration_read_path"]))
                if rt.Has("calibration_write_path") && Trim(String(rt["calibration_write_path"])) != ""
                    gCalWritePath := Trim(String(rt["calibration_write_path"]))
                if rt.Has("focus_input_before_copy")
                    gFocusInputBeforeCopy := BooleanVal(rt["focus_input_before_copy"])
                if rt.Has("copy_steps") && rt["copy_steps"] is Array
                    gCopySteps := rt["copy_steps"]
                if rt.Has("copy_steps_summary")
                    gCopyStepsSummary := Trim(String(rt["copy_steps_summary"]))
                if rt.Has("gui_mode")
                    gGuiMode := BooleanVal(rt["gui_mode"])
                if rt.Has("suppress_tooltips")
                    gSuppressTooltips := BooleanVal(rt["suppress_tooltips"])
                else
                    gSuppressTooltips := gGuiMode
                try gRuntimeConfigMtime := FileGetTime(RUNTIME_CONFIG_PATH, "M")
                if (gSuppressTooltips || gGuiMode)
                    ToolTip()
                if rt.Has("ahk") && rt["ahk"] is Map {
                    for k, v in rt["ahk"]
                        gCfg[k] := v
                }
                if (rt.Has("warnings") && rt["warnings"] is Array && rt["warnings"].Length > 0) {
                    gProfileError := String(rt["warnings"][1])
                }
            }
        } catch as err {
            ShowTip("ahk_runtime.json error: " . err.Message, 5000)
            loadedFromRuntime := false
        }
    }

    if (!loadedFromRuntime) {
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
            if (profName != "") {
                ApplyProfile(profName)
                gActiveModelId := gActiveProfile
            }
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

        if (gCfg.Has("copy_steps") && gCfg["copy_steps"] is Array && gCfg["copy_steps"].Length > 0)
            gCopySteps := gCfg["copy_steps"]
        if gCfg.Has("focus_input_before_copy")
            gFocusInputBeforeCopy := BooleanVal(gCfg["focus_input_before_copy"])
    }

    ; Overlay freshest calibration file (prefer write path if it exists so recalibration overrides stale runtime export)
    calToRead := (gCalWritePath != "" && FileExist(gCalWritePath)) ? gCalWritePath : gCalReadPath
    if (calToRead != "" && FileExist(calToRead)) {
        try {
            cal := JsonParse(FileRead(calToRead, "UTF-8"))
            if (cal is Map) {
                for k, v in cal {
                    gCfg[k] := v
                }
            }
        } catch as err {
            if InStr(StrLower(calToRead), "ahk_calibration.json")
                ShowTip("ahk_calibration.json error: " . err.Message, 6000)
            else
                ShowTip(DisplayRelPath(calToRead) . " error: " . err.Message, 6000)
        }
    }

    if (gActiveModelId = "")
        gActiveModelId := (gActiveProfile != "") ? gActiveProfile : "gemini"
    if !(gCopySteps is Array) || gCopySteps.Length = 0
        gCopySteps := BuildLegacyCopySteps(gCfg)
    gCalSteps := ExtractClickPoints(gCopySteps)
    if (gCfg.Has("step_coords") && gCfg["step_coords"] is Map)
        gStepCoords := gCfg["step_coords"]
    else
        gStepCoords := Map()
    if (gCopyStepsSummary = "")
        gCopyStepsSummary := FormatCopyStepsSummary(gCopySteps)
    gCfg["copy_mode"] := (StrLower(Trim(String(gCfg.Get("copy_mode", "keyboard")))) = "click") ? "click" : "keyboard"
}

JsonStringify(val) {
    if (val is Map) {
        out := "{"
        first := true
        for k, v in val {
            if (!first)
                out .= ","
            first := false
            out .= '"' . JsonEscape(String(k)) . '":' . JsonStringify(v)
        }
        return out . "}"
    }
    if (val is Array) {
        out := "["
        first := true
        for _, v in val {
            if (!first)
                out .= ","
            first := false
            out .= JsonStringify(v)
        }
        return out . "]"
    }
    if (val is Integer)
        return String(val)
    if (val is Float)
        return String(val)
    return '"' . JsonEscape(String(val)) . '"'
}

SaveCalibration(path, data) {
    stepCoords := (data.Has("step_coords") && data["step_coords"] is Map) ? data["step_coords"] : Map()
    payload := Map()
    for k, v in data {
        payload[k] := v
    }
    payload["chat_hwnd"] := Integer(data["chat_hwnd"])
    payload["chat_window_title_hint"] := String(data["chat_window_title_hint"])
    payload["chat_input_x"] := Integer(data["chat_input_x"])
    payload["chat_input_y"] := Integer(data["chat_input_y"])
    payload["stop_btn_x"] := Integer(data["stop_btn_x"])
    payload["stop_btn_y"] := Integer(data["stop_btn_y"])
    payload["stop_btn_idle_color"] := String(data["stop_btn_idle_color"])
    payload["copy_btn_x"] := Integer(data.Get("copy_btn_x", 0))
    payload["copy_btn_y"] := Integer(data.Get("copy_btn_y", 0))
    payload["step_coords"] := stepCoords

    AtomicWriteUtf8Raw(path, JsonStringify(payload))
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

RecordLastNotice(text) {
    global STATUS_PATH, gNoticeSeq, gLastNoticeId, gLastNoticeText, gLastNoticeTs, gLastState, gLastTurn, gLastCmdId, gHealth, gHealthDetail, gConsecFailures
    gNoticeSeq += 1
    gLastNoticeId := gNoticeSeq
    gLastNoticeText := String(text)
    gLastNoticeTs := FormatTime(, "yyyy-MM-ddTHH:mm:ss")
    json := '{'
        . '"state":"' . JsonEscape(gLastState) . '",'
        . '"turn":' . Integer(gLastTurn) . ','
        . '"command":"notice",'
        . '"command_id":' . Integer(gLastCmdId) . ','
        . '"message":"' . JsonEscape(gLastNoticeText) . '",'
        . '"health":"' . JsonEscape(gHealth) . '",'
        . '"health_detail":"' . JsonEscape(gHealthDetail) . '",'
        . '"consecutive_failures":' . Integer(gConsecFailures) . ','
        . '"last_notice":{"id":' . Integer(gLastNoticeId) . ',"message":"' . JsonEscape(gLastNoticeText) . '","timestamp":"' . gLastNoticeTs . '"},'
        . '"updated_at":"' . gLastNoticeTs . '",'
        . '"source":"ahk"'
        . '}'
    AtomicWriteUtf8Raw(STATUS_PATH, json)
}

ShowTip(text, ms := 2500, allowInGui := false) {
    global gGuiMode, gSuppressTooltips
    static clearTip := () => ToolTip()
    if (!allowInGui && (gSuppressTooltips || gGuiMode)) {
        RecordLastNotice(text)
        return
    }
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
