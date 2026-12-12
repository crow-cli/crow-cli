"""Run Python-style commands in the frozen executable."""
import builtins
import os
import runpy
import sys
import traceback
import warnings


def run(argv):
    args = argv[1:]
    flags = set()
    warning_options = []
    target = None
    value = None
    i = 0
    options_seen = False
    while i < len(args):
        arg = args[i]
        if arg == '--':
            options_seen = True
            i += 1
            break
        if not arg.startswith('-') or arg == '-':
            break
        options_seen = True
        j = 1
        while j < len(arg):
            flag = arg[j]
            if flag in 'bBdEIOPqsSuvx':
                flags.add(flag)
                j += 1
            elif flag in 'WXcm':
                val = arg[j + 1:]
                if not val:
                    i += 1
                    if i >= len(args):
                        return None
                    val = args[i]
                if flag in 'cm':
                    target, value = flag, val
                elif flag == 'W':
                    warning_options.append(val)
                break
            else:
                return None
        i += 1
        if target:
            break
    if target is None:
        if i >= len(args):
            return None
        value = args[i]
        i += 1
        if value == '-':
            target = '-'
        elif options_seen or value.endswith(('.py', '.pyw')) or (any(s in value for s in (os.sep, os.altsep) if s) and os.path.isfile(value)):
            target = 'script'
        else:
            return None
    rest = args[i:]
    sys.argv = [('-c' if target == 'c' else value), *rest]
    if 'B' in flags:
        sys.dont_write_bytecode = True
    if 'u' in flags:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(write_through=True)
    for option in warning_options:
        warnings._setoption(option)
    prefix = []
    if 'P' not in flags and 'I' not in flags:
        prefix.append(os.path.abspath(os.path.dirname(value)) if target == 'script' else os.getcwd() if target == 'm' else '')
    if 'E' not in flags and 'I' not in flags and 'PYTHONPATH' in os.environ:
        prefix.extend(os.environ['PYTHONPATH'].split(os.pathsep))
    sys.path[:0] = prefix
    try:
        if target == 'script':
            if not os.path.isfile(value):
                print(f"can't open file {value!r}: No such file or directory", file=sys.stderr)
                raise SystemExit(2)
            runpy.run_path(value, run_name='__main__')
        elif target == 'm':
            runpy.run_module(value, run_name='__main__', alter_sys=True)
        else:
            code = value if target == 'c' else sys.stdin.read()
            exec(compile(code, '<string>' if target == 'c' else '<stdin>', 'exec'), {'__name__': '__main__', '__builtins__': builtins})
    except SystemExit:
        raise
    except BaseException:
        traceback.print_exc()
        raise SystemExit(1)
    raise SystemExit(0)
