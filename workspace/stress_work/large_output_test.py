import sys

pad_a = 'A'.ljust(40, 'A')
pad_b = 'B'.ljust(40, 'B')
out_lines = ['STDOUT_START'] + [f'out_line_{i:04d}*' + pad_a for i in range(180)] + ['STDOUT_END']
err_lines = ['STDERR_START'] + [f'err_line*{i:04d}_' + pad_b for i in range(160)] + ['STDERR_END']
print(chr(10).join(out_lines))
print(chr(10).join(err_lines), file=sys.stderr)
