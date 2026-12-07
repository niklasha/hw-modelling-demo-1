#!/usr/bin/env python3
"""Scan an AVR image for code the compiler is known to get wrong.

The Verus proofs are about the Rust source.  What runs is what rustc and
LLVM's AVR backend make of it, so the compiler is in the trusted base.
This script checks the final image for the miscompilations found while
building vcharge, so that they cannot come back unnoticed.

R0-SREG  For a stack slot more than 62 bytes above Y, LLVM moves Y with
         adiw/sbiw and, because that changes the flags, saves SREG in the
         scratch register r0 around it:

             in   r0, 0x3f       ; save SREG
             adiw r28, k
             std  Y+q, rN        ; the spill
             sbiw r28, k
             out  0x3f, r0       ; restore SREG

         If the value being spilled is r0 itself (the low byte of a `mul`,
         spilled without a copy), `in r0, 0x3f` has already overwritten it
         and SREG is stored instead.  In vcharge this zeroed the low byte
         of every threshold kstep computed: the over-voltage guard of a 1S
         NMC pack became 4096 mV instead of 4225 mV.

Any read of r0 between the save and the restore reads SREG, which no code
means to do, so any such read is reported.

Run: python3 tools/avr_codegen_check.py path/to/image.elf
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

LINE = re.compile(r"^\s*([0-9a-f]+):\t(?:[0-9a-f]{2} )+\s*\t(\S+)\s*(.*?)\s*(?:;.*)?$")
FUNC = re.compile(r"^([0-9a-f]+) <(.+)>:$")
WINDOW = 12   # the save/restore pair brackets a few instructions at most


@dataclass
class Finding:
    rule: str
    function: str
    address: int
    code: list[str]

    def __str__(self) -> str:
        body = "\n".join(f"      {c}" for c in self.code)
        return f"{self.rule} in {self.function} at {self.address:#x}:\n{body}"


def disassemble(elf: str) -> str:
    tool = shutil.which("avr-objdump")
    if not tool:
        raise RuntimeError("avr-objdump not found")
    return subprocess.run([tool, "-d", elf], capture_output=True, text=True,
                          check=True).stdout


def parse(text: str) -> list[tuple[str, int, str, str]]:
    """(function, address, mnemonic, operands) for every instruction"""
    out, func = [], "?"
    for line in text.splitlines():
        m = FUNC.match(line)
        if m:
            func = m.group(2)
            continue
        m = LINE.match(line)
        if m:
            out.append((func, int(m.group(1), 16), m.group(2), m.group(3)))
    return out


# Instructions whose first operand is written and not read
WRITE_FIRST = {"in", "ld", "ldd", "lds", "pop", "mov", "movw", "ldi", "lpm", "elpm"}
# Instructions that write r1:r0 without naming them
WRITES_R0 = {"mul", "muls", "mulsu", "fmul", "fmuls", "fmulsu"}
# Control transfer: the window is only checked along straight-line code
FLOW = re.compile(r"^(rjmp|jmp|rcall|call|icall|ijmp|eicall|eijmp|ret|reti|br\w+|sbrc|sbrs|sbic|sbis|cpse)$")


def reads_r0(op: str, args: str) -> bool:
    ops = [a.strip() for a in args.split(",")] if args else []
    if op in WRITE_FIRST and ops:
        ops = ops[1:]
    return "r0" in ops


def r0_sreg(insns) -> list[Finding]:
    found = []
    for i, (func, addr, op, args) in enumerate(insns):
        if not (op == "in" and args.replace(" ", "") == "r0,0x3f"):
            continue
        for j in range(i + 1, min(i + 1 + WINDOW, len(insns))):
            f2, _, op2, args2 = insns[j]
            if f2 != func or FLOW.match(op2):
                break
            if op2 == "out" and args2.replace(" ", "") == "0x3f,r0":
                inner = insns[i + 1:j]
                rule = None
                if any(reads_r0(o, a) for _, _, o, a in inner):
                    rule = "R0-SREG"          # reads SREG where a value was meant
                elif any(o in WRITES_R0 or (o in WRITE_FIRST and a.split(",")[0].strip() == "r0")
                         for _, _, o, a in inner):
                    rule = "R0-SREG-CLOBBER"  # the saved flags are overwritten
                if rule:
                    found.append(Finding(rule, func, addr,
                                         [f"{a:5x}: {o} {x}" for _, a, o, x in insns[i:j + 1]]))
                break
    return found


def check(elf: str) -> list[Finding]:
    return r0_sreg(parse(disassemble(elf)))


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    findings = check(sys.argv[1])
    for f in findings:
        print(f)
    print(f"{len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
