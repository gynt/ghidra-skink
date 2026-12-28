"""
Constructors and destructors of classes with global instances.

The C++ runtime builds every global object of a class with a constructor in a tiny
compiler-generated function, its dynamic initializer: it loads the global's address
into ecx, calls the constructor and, when the class has a destructor, registers a
second tiny function with atexit, the atexit destructor. Ghidra shows both as ordinary
functions and the constructor as a member returning `X *`.

skink.ghidra.static_init reads those stubs from a program into StaticInitializer
records. build_lifecycles turns them into a ClassLifecycle per class: which members are
really constructors or the destructor, and how the default constructor and destructor
are declared. The exporter then writes real constructors and destructors, and leaves
the generated stubs to the compiler.
"""

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Set

log = logging.getLogger(__name__)

# AtexitStub.kind
STUB_RET = "ret"      # a bare ret: the destructor is empty and inline
STUB_EMPTY = "empty"  # mov ecx, global; jmp to a function that only returns: an empty out-of-line destructor
STUB_JUMP = "jump"    # mov ecx, global; jmp to a function that does work: the destructor
STUB_BODY = "body"    # anything else

# ClassLifecycle.default_constructor
DEFAULT_NONE = "none"          # no default constructor
DEFAULT_INLINE = "inline"      # X() {}       kept for members of other classes that hold an X by value
DEFAULT_DECLARED = "declared"  # X();         empty and out of line, the original folded it into another function
DEFAULT_UNCHANGED = "unchanged"  # the placeholder skink writes for every class

# ClassLifecycle.destructor
DESTRUCTOR_NONE = "none"
DESTRUCTOR_INLINE = "inline"      # ~X() {}
DESTRUCTOR_DECLARED = "declared"  # ~X();
DESTRUCTOR_MEMBER = "member"      # a member of the class is the destructor


@dataclass(frozen=True)
class AtexitStub:
  address: int
  kind: str
  global_address: int | None = None
  target: int | None = None


@dataclass(frozen=True)
class StaticInitializer:
  """A dynamic initializer: constructs global_address with constructor, then registers atexit."""
  address: int
  global_address: int | None
  constructor: int | None = None
  constructor_is_empty: bool = False  # the constructor only returns this: an empty one the linker folded
  has_arguments: bool = False
  atexit: AtexitStub | None = None


@dataclass
class ClassLifecycle:
  namespace: str  # the class's namespace path, e.g. "_HoldStrong::UI::Menu"
  constructors: List[int] = field(default_factory=list)
  default_constructor: str = DEFAULT_UNCHANGED
  destructor: str = DESTRUCTOR_NONE
  destructor_member: int | None = None
  globals: List[int] = field(default_factory=list)
  # what the original linker folded an empty out-of-line constructor or destructor into
  constructor_folded_into: int | None = None
  destructor_folded_into: int | None = None
  # The class has a global instance, but the program no dynamic initializer for it. So it has no destructor: even an
  # empty one would be registered with atexit, by an initializer. The constructor, if any, is empty and inline.
  without_initializer: bool = False

  @property
  def name(self) -> str:
    return self.namespace.split("::")[-1]

  def is_converted(self) -> bool:
    """False when the class keeps the placeholder constructor and destructor skink writes by default."""
    return bool(self.constructors) or self.default_constructor != DEFAULT_UNCHANGED or self.destructor != DESTRUCTOR_NONE


@dataclass
class Lifecycles:
  classes: Dict[str, ClassLifecycle] = field(default_factory=dict)
  # globals defined with constructor arguments (StructResolver::ConstructedInstance)
  constructed_instances: Set[int] = field(default_factory=set)
  # the dynamic initializers and atexit destructors the compiler generates from the definitions
  synthetic_functions: Set[int] = field(default_factory=set)
  # short names ("Namespace::function") of the functions empty constructors and destructors were folded into
  function_names: Dict[int, str] = field(default_factory=dict)

  def for_class(self, namespace: str) -> ClassLifecycle | None:
    return self.classes.get(namespace)

  def is_constructor(self, address: int) -> bool:
    return any(address in c.constructors for c in self.classes.values())

  def is_destructor(self, address: int) -> bool:
    return any(address == c.destructor_member for c in self.classes.values())


def _location_to_namespace(location: str, name: str) -> str:
  parts = [p for p in location.split("/") if p] + [name]
  return "::".join(parts)


def build_lifecycles(initializers: Iterable[StaticInitializer],
                     global_type: Callable[[int], str | None],
                     function_namespace: Callable[[int], str | None],
                     embedded_types: Set[str] = set(),
                     function_name: Callable[[int], str | None] = lambda address: None,
                     global_types: Iterable[str] = ()) -> Lifecycles:
  """
  global_type(address): the namespace path of the class a global is an instance of, or None
  function_namespace(address): the namespace path of a function
  embedded_types: namespace paths of classes held by value in another struct; those keep an empty default constructor
  function_name(address): a short name of a function, for comments about folded functions
  global_types: namespace paths of the classes with a global instance. Those no initializer builds have no destructor.
    Ignored when there are no initializers at all: then they were not found, rather than absent.
  """
  by_class: Dict[str, List[StaticInitializer]] = {}
  for init in initializers:
    gaddr = init.global_address
    if gaddr is None and init.atexit:
      gaddr = init.atexit.global_address
    if gaddr is None:
      continue
    cls = global_type(gaddr)
    if not cls:
      continue
    by_class.setdefault(cls, []).append(init)

  result = Lifecycles()
  for cls, inits in sorted(by_class.items()):
    lifecycle = _class_lifecycle(cls, inits, function_namespace, embedded_types)
    if not lifecycle:
      continue
    result.classes[cls] = lifecycle
    for init in inits:
      if init.constructor is not None and not init.constructor_is_empty and init.has_arguments:
        result.constructed_instances.add(init.global_address)  # type: ignore
      result.synthetic_functions.add(init.address)
      if init.atexit:
        result.synthetic_functions.add(init.atexit.address)
    for address in (lifecycle.constructor_folded_into, lifecycle.destructor_folded_into):
      if address is not None:
        name = function_name(address)
        if name:
          result.function_names[address] = name
  if by_class:
    for cls in sorted(set(global_types) - by_class.keys()):
      result.classes[cls] = ClassLifecycle(namespace=cls, without_initializer=True)
  return result


def _class_lifecycle(cls: str, inits: List[StaticInitializer],
                     function_namespace: Callable[[int], str | None],
                     embedded_types: Set[str]) -> ClassLifecycle | None:
  kinds = set()
  constructors: List[int] = []
  for init in inits:
    if init.constructor is None:
      kinds.add("none")
    elif init.constructor_is_empty:
      kinds.add("empty")
    elif function_namespace(init.constructor) == cls:
      kinds.add("call")
      if init.constructor not in constructors:
        constructors.append(init.constructor)
    else:
      log.warning(f"{cls}: initializer {init.address:#010x} calls {init.constructor:#010x}, which is not a member of the class")
      return None
  if len(kinds) != 1:
    log.warning(f"{cls}: the initializers disagree about the constructor ({', '.join(sorted(kinds))})")
    return None
  kind = kinds.pop()

  stubs = [init.atexit for init in inits]
  destructor, destructor_member, destructor_folded_into = DESTRUCTOR_NONE, None, None
  if any(stubs):
    if not all(stubs):
      log.warning(f"{cls}: some initializers register a destructor and some do not")
      return None
    stub_kinds = set()
    for stub in stubs:
      assert stub
      if stub.kind == STUB_RET:
        stub_kinds.add((DESTRUCTOR_INLINE, None))
      elif stub.kind == STUB_EMPTY:
        stub_kinds.add((DESTRUCTOR_DECLARED, None))
        destructor_folded_into = stub.target
      elif stub.kind == STUB_JUMP and stub.target is not None and function_namespace(stub.target) == cls:
        stub_kinds.add((DESTRUCTOR_MEMBER, stub.target))
      elif stub.kind == STUB_JUMP:
        # folded into an identical destructor of another class
        stub_kinds.add((DESTRUCTOR_DECLARED, None))
      else:
        log.warning(f"{cls}: the atexit destructor {stub.address:#010x} does more than call the destructor")
        return None
    if len(stub_kinds) != 1:
      log.warning(f"{cls}: the atexit destructors disagree ({stub_kinds})")
      return None
    destructor, destructor_member = stub_kinds.pop()

  if kind == "call":
    default = DEFAULT_INLINE if cls in embedded_types else DEFAULT_NONE
  elif kind == "empty":
    default = DEFAULT_DECLARED
  else:
    default = DEFAULT_UNCHANGED

  lifecycle = ClassLifecycle(namespace=cls, constructors=constructors, default_constructor=default,
                             destructor=destructor, destructor_member=destructor_member,
                             globals=[i.global_address or (i.atexit.global_address if i.atexit else 0) for i in inits],
                             constructor_folded_into=inits[0].constructor if kind == "empty" else None,
                             destructor_folded_into=destructor_folded_into if destructor == DESTRUCTOR_DECLARED else None)
  if not lifecycle.is_converted():
    return None
  return lifecycle


def build_lifecycles_from_project(initializers: Iterable[StaticInitializer], project) -> Lifecycles:
  """build_lifecycles with the globals, functions and structs of a skink Project (after build_database)."""

  def global_type(address: int) -> str | None:
    ddr = project.db_defineddata.get(address)
    if not ddr:
      return None
    p = ddr.properties.additionalProperties
    if "*" in p.typeName or "[" in p.typeName or p.typeLocation in ("", "/"):
      return None
    return _location_to_namespace(p.typeLocation, p.typeName)

  def function_namespace(address: int) -> str | None:
    fr = project.db_function.get(address)
    if not fr:
      return None
    return fr.properties.additionalProperties.namespace

  def function_name(address: int) -> str | None:
    fr = project.db_function.get(address)
    if not fr:
      return None
    p = fr.properties.additionalProperties
    return "::".join(([p.namespace.split("::")[-1]] if p.namespace else []) + [p.name])

  embedded: Set[str] = set()
  for dtr in project.db_datatype.values():
    message = getattr(dtr, "message", None)
    if getattr(message, "text", None) != "DT.Struct":
      continue
    fields = getattr(dtr.properties.additionalProperties, "fields", None) or {}
    for f in fields.values():
      t = f.type
      while t is not None and t.kind == "array":
        t = t.subtype
      if t is not None and t.kind == "struct":
        embedded.add(_location_to_namespace(t.location, t.name))

  types = (global_type(address) for address in list(project.db_defineddata) if isinstance(address, int))
  global_types = {t for t in types if t}

  return build_lifecycles(initializers, global_type, function_namespace, embedded, function_name, global_types)
