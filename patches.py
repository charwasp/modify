import re
import struct
from urllib.parse import urlsplit


def validate_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname
            or parsed.query or parsed.fragment or not parsed.path.endswith('/')):
        raise ValueError('Replacement URL must be an absolute HTTP(S) URL ending in /, without query or fragment')
    return url.encode('ascii')


def elf_text(data):
    """Return machine, file offset, virtual address and size of .text."""
    if data[:4] != b'\x7fELF' or data[5] != 1:
        raise ValueError('Expected a little-endian ELF library')
    machine = struct.unpack_from('<H', data, 18)[0]
    if data[4] == 2:
        shoff = struct.unpack_from('<Q', data, 40)[0]
        entsize, count, names_index = struct.unpack_from('<HHH', data, 58)
        fmt = '<IIQQQQ'
    elif data[4] == 1:
        shoff = struct.unpack_from('<I', data, 32)[0]
        entsize, count, names_index = struct.unpack_from('<HHH', data, 46)
        fmt = '<IIIIII'
    else:
        raise ValueError('Unsupported ELF class')
    sections = [struct.unpack_from(fmt, data, shoff + i * entsize) for i in range(count)]
    names = sections[names_index]
    strings = data[names[4]:names[4] + names[5]]
    for name, kind, flags, addr, offset, size in sections:
        if strings[name:].split(b'\0', 1)[0] == b'.text':
            if offset + size > len(data):
                raise ValueError('Truncated ELF .text section')
            return machine, offset, addr, size
    raise ValueError('ELF library has no .text section')


def trace_builder(data, start, address, machine):
    """Trace the straight-line XOR builder, recording each character instruction.

    Unknown values stay unknown; calls invalidate caller-saved registers. Only
    byte-sized stack slots are needed by the observed ARM64 and Thumb builders.
    """
    import capstone as cs

    if machine == 183:
        md = cs.Cs(cs.CS_ARCH_ARM64, cs.CS_MODE_LITTLE_ENDIAN)
        argument = 'w1'
        volatile = {f'{prefix}{i}' for prefix in ('w', 'x') for i in range(19)}
    elif machine == 40:
        md = cs.Cs(cs.CS_ARCH_ARM, cs.CS_MODE_THUMB)
        argument = 'r1'
        volatile = {'r0', 'r1', 'r2', 'r3', 'r12', 'lr'}
    else:
        raise ValueError(f'Unsupported ELF machine: {machine}')
    md.detail = True
    regs, slots, chars, sites, calls = {}, {}, [], [], []
    pending = None
    target = None
    for ins in md.disasm(data[start:start + 2048], address):
        ops = ins.operands
        mnemonic = ins.mnemonic.removesuffix('.w')
        offset = start + ins.address - address
        reg = lambda op: ins.reg_name(op.reg)
        value = lambda op: op.imm if op.type == cs.CS_OP_IMM else regs.get(reg(op))
        if mnemonic == 'ret' or (mnemonic == 'pop' and 'pc' in ins.op_str):
            return bytes(chars), sites, calls
        if mnemonic.startswith('b') and mnemonic != 'bl':
            return None
        if mnemonic in ('mov', 'movs') and len(ops) == 2:
            regs[reg(ops[0])] = value(ops[1])
        elif mnemonic in ('strb', 'sturb'):
            mem = ops[1].mem
            slots[(mem.base, mem.disp)] = regs.get(reg(ops[0]))
        elif mnemonic in ('ldrb', 'ldurb', 'ldrsb'):
            mem = ops[1].mem
            regs[reg(ops[0])] = slots.get((mem.base, mem.disp))
        elif mnemonic == 'eor' and len(ops) == 3 and reg(ops[0]) == argument:
            if ins.size != 4:
                return None
            a, b = value(ops[1]), value(ops[2])
            regs[argument] = None if a is None or b is None else (a ^ b) & 255
            pending = offset
        elif mnemonic == 'bl':
            if pending is None or regs.get(argument) is None:
                return None
            call_target = ops[0].imm
            if target is not None and target != call_target:
                return None
            target = call_target
            chars.append(regs[argument])
            sites.append(pending)
            calls.append(offset)
            pending = None
            for name in volatile:
                regs.pop(name, None)
        else:
            # Do not carry a stale known value through an instruction we do
            # not model (for example, a changed key-generation instruction).
            for written in ins.regs_access()[1]:
                regs.pop(ins.reg_name(written), None)
    return None


def find_url_builder(data):
    machine, offset, address, size = elf_text(data)
    if machine == 183:
        # mov w8, #0x5a; mov w9, #0x32 (the first character is 'h').
        pattern = struct.pack('<II', 0x52800b48, 0x52800649)
        alignment = 4
    elif machine == 40:
        pattern = b'\x5a\x20'  # movs r0, #0x5a
        alignment = 2
    else:
        raise ValueError(f'Unsupported ELF machine: {machine}')
    text = data[offset:offset + size]
    matches = []
    cursor = 0
    while (index := text.find(pattern, cursor)) != -1:
        cursor = index + 1
        if index % alignment:
            continue
        trace = trace_builder(data, offset + index, address + index, machine)
        if trace is None:
            continue
        url, sites, calls = trace
        if re.fullmatch(rb'https?://[A-Za-z0-9._:/-]+/assets/', url):
            matches.append((url, sites, calls))
    if len(matches) != 1:
        raise ValueError(f'Expected one obfuscated asset URL builder, found {len(matches)} (machine {machine})')
    return machine, matches[0]


def patch_server_library(data, replacement_url, original_url=None):
    replacement = validate_url(replacement_url)
    if original_url and original_url.encode('ascii') in data:
        original = original_url.encode('ascii')
        if len(original) != len(replacement):
            raise ValueError(f'Package URL byte length mismatch: {len(original)} != {len(replacement)}')
        return data.replace(original, replacement), original_url, 'plaintext'
    machine, (original, sites, calls) = find_url_builder(data)
    if len(original) != len(replacement):
        raise ValueError(f'Package URL byte length mismatch: {len(original)} != {len(replacement)}')
    patched = bytearray(data)
    for offset, char in zip(sites, replacement):
        if machine == 183:
            instruction = struct.pack('<I', 0x52800001 | (char << 5))  # mov w1, #char
        else:
            instruction = struct.pack('<HH', 0xf04f, 0x0100 | char)  # mov.w r1, #char
        patched[offset:offset + 4] = instruction
    return bytes(patched), original.decode('ascii'), 'XOR builder'


METHOD = re.compile(r'^\.method (?P<header>[^\n]+)\n(?P<body>.*?)^\.end method', re.M | re.S)
ACTIVITY = 'Lorg/cocos2dx/cpp/AppActivity;'


def patch_activity(source, package_name, new_package_name, signature_digest=None):
    """Patch the app's digest provider, including its obfuscated delegate.

    The native code expects the original certificate digest. Use the activity's
    own whitelist, and leave third-party SDK certificate checks alone.
    """
    methods = {m['header'].split()[-1]: m for m in METHOD.finditer(source)}
    initializer = methods.get('<clinit>()V')
    hashes = set(re.findall(r'const-string(?:/jumbo)? \w+, "([0-9A-Fa-f]{64})"',
                            initializer['body'] if initializer else ''))
    if signature_digest is not None:
        hashes = {digest for digest in hashes if digest.upper() == signature_digest.upper()}
    if len(hashes) != 1:
        raise ValueError(f'Expected one original signing certificate digest, found {len(hashes)}')
    digest = hashes.pop()
    getter = methods.get('getSignatureHash()Ljava/lang/String;')
    if getter is None or 'static' not in getter['header'].split():
        raise ValueError('Cannot find static AppActivity.getSignatureHash()')
    targets = {'getSignatureHash()Ljava/lang/String;'}
    # Newer builds delegate the certificate check to an R8-renamed instance method.
    delegates = re.findall(re.escape(ACTIVITY) + r'->([^\s(]+\(\)Ljava/lang/String;)', getter['body'])
    for name in delegates:
        method = methods.get(name)
        if method is None or 'Landroid/content/pm/PackageManager;' not in method['body']:
            raise ValueError(f'Unrecognized signature digest delegate: {name}')
        targets.add(name)

    def replace(match):
        if match['header'].split()[-1] not in targets:
            return match[0]
        return (f'.method {match["header"]}\n    .locals 1\n\n'
                f'    const-string v0, "{digest}"\n\n'
                '    return-object v0\n.end method')

    patched = METHOD.sub(replace, source)
    # onCreate and the native-facing isOfficialBuild both check this literal.
    patched = patched.replace(f'"{package_name}"', f'"{new_package_name}"')
    return patched, digest
