from pathlib import Path
import json

p = Path('stress_work/sanitizer_probe.txt')
raw = p.read_bytes()
text = raw.decode('utf-8')
bom = bytes([0xEF, 0xBB, 0xBF])
crlf = bytes([13, 10])
zwsp = chr(0x200B)
nbsp = chr(0x00A0)
report = {
    'byte_len': len(raw),
    'has_utf8_bom': raw.startswith(bom),
    'has_zwsp': zwsp in text,
    'has_nbsp': nbsp in text,
    'has_crlf': crlf in raw,
    'has_arabic': 'مرحبا' in text,
    'has_symbols': 'αβγ' in text and '€' in text,
    'text_lines': text.splitlines(),
}
print(json.dumps(report, ensure_ascii=False, indent=2))
