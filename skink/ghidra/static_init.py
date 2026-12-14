"""
Reads the dynamic initializers and atexit destructors of global objects from a Ghidra Program.

A dynamic initializer has one of these shapes (MSVC, x86):

  [argument pushes] mov ecx, GLOBAL ; call CONSTRUCTOR ; [push STUB ; call atexit ; pop ecx] ; ret
  mov ecx, GLOBAL ; jmp CONSTRUCTOR                       (no destructor: a tail call)
  push STUB ; call atexit ; pop ecx ; ret                 (an inline empty constructor)

and the atexit destructor STUB one of

  ret                                                     (an inline empty destructor)
  mov ecx, GLOBAL ; jmp DESTRUCTOR

Only functions in the given namespaces are read as initializers; the rest of their shape
is decided from the instructions, so functions there that do something else are skipped.
"""

import logging
from typing import Iterable, List

from skink.architecture.lifecycles import (STUB_BODY, STUB_EMPTY, STUB_JUMP, STUB_RET, AtexitStub,
                                           StaticInitializer)

log = logging.getLogger(__name__)

_MAX_STUB_INSTRUCTIONS = 64


def _instructions(program, address: int, limit: int = _MAX_STUB_INSTRUCTIONS) -> List:
  """The instructions from address up to the first ret or jmp."""
  listing = program.getListing()
  addr = program.getAddressFactory().getDefaultAddressSpace().getAddress(address)
  out = []
  ins = listing.getInstructionAt(addr)
  while ins is not None and len(out) < limit:
    out.append(ins)
    m = ins.getMnemonicString()
    if m in ("RET", "JMP"):
      break
    ins = ins.getNext()
  return out


def _scalar(ins, index: int) -> int | None:
  s = ins.getScalar(index)
  if s is None:
    return None
  return s.getUnsignedValue()


def _flow_target(ins) -> int | None:
  flows = ins.getFlows()
  if not flows or len(flows) != 1:
    return None
  return flows[0].getOffset()


def _is(ins, mnemonic: str, *operands: str) -> bool:
  if ins.getMnemonicString() != mnemonic:
    return False
  for i, op in enumerate(operands):
    if ins.getDefaultOperandRepresentation(i) != op:
      return False
  return True


def _mov_ecx_imm(ins) -> int | None:
  if ins.getMnemonicString() == "MOV" and ins.getDefaultOperandRepresentation(0) == "ECX":
    return _scalar(ins, 1)
  return None


def _only_returns(program, address: int) -> bool:
  ins = _instructions(program, address, limit=2)
  return len(ins) == 1 and ins[0].getMnemonicString() == "RET"


def _returns_this(program, address: int) -> bool:
  ins = _instructions(program, address, limit=3)
  return len(ins) == 2 and _is(ins[0], "MOV", "EAX", "ECX") and ins[1].getMnemonicString() == "RET"


def read_atexit_stub(program, address: int) -> AtexitStub:
  ins = _instructions(program, address, limit=4)
  if len(ins) == 1 and ins[0].getMnemonicString() == "RET":
    return AtexitStub(address=address, kind=STUB_RET)
  if len(ins) == 2 and ins[1].getMnemonicString() == "JMP":
    gaddr = _mov_ecx_imm(ins[0])
    target = _flow_target(ins[1])
    if gaddr is not None and target is not None:
      kind = STUB_EMPTY if _only_returns(program, target) else STUB_JUMP
      return AtexitStub(address=address, kind=kind, global_address=gaddr, target=target)
  return AtexitStub(address=address, kind=STUB_BODY)


def _is_atexit(program, address: int | None, atexit_names: Iterable[str]) -> bool:
  if address is None:
    return False
  f = program.getFunctionManager().getFunctionAt(program.getAddressFactory().getDefaultAddressSpace().getAddress(address))
  if f is None:
    return False
  if f.isThunk():
    f = f.getThunkedFunction(True)
  return f is not None and f.getName() in atexit_names


def _read_initializer(program, address: int, atexit_names: Iterable[str]) -> StaticInitializer | None:
  ins = _instructions(program, address)
  if not ins:
    return None
  last = ins[-1]

  if last.getMnemonicString() == "JMP":
    # mov ecx, GLOBAL ; jmp CONSTRUCTOR
    if len(ins) != 2:
      return None
    gaddr, ctor = _mov_ecx_imm(ins[0]), _flow_target(last)
    if gaddr is None or ctor is None:
      return None
    return StaticInitializer(address=address, global_address=gaddr, constructor=ctor,
                             constructor_is_empty=_returns_this(program, ctor))

  if last.getMnemonicString() != "RET":
    return None
  body = ins[:-1]

  atexit = None
  if len(body) >= 3 and body[-3].getMnemonicString() == "PUSH" and body[-2].getMnemonicString() == "CALL" \
      and _is(body[-1], "POP", "ECX") and _is_atexit(program, _flow_target(body[-2]), atexit_names):
    stub = _scalar(body[-3], 0)
    if stub is None:
      return None
    atexit = read_atexit_stub(program, stub)
    body = body[:-3]

  if not body:
    if atexit is None:
      return None
    return StaticInitializer(address=address, global_address=atexit.global_address, atexit=atexit)

  # [argument pushes] mov ecx, GLOBAL ; call CONSTRUCTOR
  if len(body) < 2 or body[-1].getMnemonicString() != "CALL":
    return None
  gaddr, ctor = _mov_ecx_imm(body[-2]), _flow_target(body[-1])
  if gaddr is None or ctor is None:
    return None
  if any(i.getMnemonicString() in ("CALL", "JMP", "RET") or i.getFlowType().isJump() for i in body[:-2]):
    return None
  return StaticInitializer(address=address, global_address=gaddr, constructor=ctor,
                           constructor_is_empty=_returns_this(program, ctor),
                           has_arguments=len(body) > 2, atexit=atexit)


def find_static_initializers(program, namespaces: Iterable[str],
                             atexit_names: Iterable[str] = ("atexit", "_atexit")) -> List[StaticInitializer]:
  """
  The dynamic initializers among the functions of the given namespaces (full Ghidra paths, e.g. "MyGame::Init").

  A function is skipped when it is the atexit destructor of another initializer, or when its shape is none of the
  ones above.
  """
  namespaces = set(namespaces)
  atexit_names = tuple(atexit_names)
  candidates = []
  for f in program.getFunctionManager().getFunctions(True):
    if f.getParentNamespace().getName(True) in namespaces:
      candidates.append(f.getEntryPoint().getOffset())

  initializers = [i for i in (_read_initializer(program, a, atexit_names) for a in candidates) if i]
  stubs = set(i.atexit.address for i in initializers if i.atexit)
  # "mov ecx, GLOBAL ; jmp X" is also the shape of an atexit destructor
  initializers = [i for i in initializers if i.address not in stubs]
  log.info(f"found {len(initializers)} dynamic initializers among {len(candidates)} functions")
  return initializers
