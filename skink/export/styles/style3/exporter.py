from skink.export.styles.templates import template_environment
from importlib.resources import path

from collections.abc import Callable
from typing import Collection
from skink.architecture.functionsignatures import FunctionSignature
from skink.architecture.namespaces.namespace import Namespace
from skink.architecture.functions.function import Function
from skink.export.enums.enumfamilies import SUFFICES
from skink.export.types import remap_type
from skink.sarif.BasicResult import BasicResult
from skink.sarif.datatypes.EnumResult import EnumResult
from skink.sarif.datatypes.BasicDataTypeResult import BasicDataTypeResult
from skink.sarif.defineddata.DefinedDataResult import DefinedDataResult
from skink.sarif.symbols.symbol import SymbolResult
from skink.sarif.functions.FunctionResult import FunctionResult
from skink.architecture.classes.cls import Class
from skink.architecture.structs.struct import Struct
from skink.architecture.unions.union import Union
from skink.architecture.typedefs import Typedef
from skink.architecture.enums import Enum
from skink.export.project.exportcontents import ExportContents
from skink.utils.OrderedSet import OrderedSet
from skink.export.context import DEFAULT, Context, FileRules, TransformationRules
from skink.architecture.common.sanitization import sanitize_calling_convention, sanitize_name
from skink.architecture.common.includes import includes_for_type_name_location
from skink.export.location import transform_location
from skink.export.mangler import *
from skink.export.mangler import _parse_type
from skink.export.util import *
from skink.export.mangler.typedefs import COMMON as TYPEDEFS_COMMON
from skink.architecture.lifecycles import (DEFAULT_DECLARED, DEFAULT_INLINE, DEFAULT_NONE, DEFAULT_UNCHANGED,
                                           DESTRUCTOR_DECLARED, DESTRUCTOR_INLINE, DESTRUCTOR_MEMBER, DESTRUCTOR_NONE,
                                           ClassLifecycle, Lifecycles)

from typing import Dict, List, Iterable, Tuple, Any

from dataclasses import dataclass, field
from dataclasses_json import dataclass_json
import logging
import re
import textwrap

DEFAULT_TEMPLATE_PATH = "skink.export.styles.style3.templates"
EXPORT_SETTINGS_CLASS_INCLUDE: Context = DEFAULT.copy() # type: ignore
EXPORT_SETTINGS_CLASS_INCLUDE.include.functions_this_parameter_type = False
EXPORT_SETTINGS_CLASS_INCLUDE.include.prefix_include = False
EXPORT_SETTINGS_CLASS_INCLUDE.include.file_extension = ".hpp"

EXPORT_SETTINGS_CLASS_INCLUDE.struct_rules.field_eol_char = False
EXPORT_SETTINGS_CLASS_INCLUDE.struct_rules.suffix = ""

EXPORT_SETTINGS_CLASS_INCLUDE.class_rules.export_constructor = False
EXPORT_SETTINGS_CLASS_INCLUDE.class_rules.suffix = ""
EXPORT_SETTINGS_CLASS_INCLUDE.class_rules.class_as_namespace = False

# EXPORT_SETTINGS_CLASS_SHIM_FILENAME: Context = DEFAULT.copy() # type: ignore
# EXPORT_SETTINGS_CLASS_SHIM_FILENAME.class_rules.suffix = "_"


@dataclass
class FunctionOverride:
  """What a function signature in Ghidra cannot express, for a function in a namespace."""
  prefix: str = ""  # in front of the return type, e.g. "__declspec(noreturn)"
  suffix: str = ""  # behind the parameters, e.g. "throw()"
  parameter_types: Dict[int, str] = field(default_factory=dict)  # by parameter index, e.g. {0: "GUID const*"}


@dataclass
class SizeExpression:
  """The bounds of an array or the value of an enum constant, where a build option decides it."""
  original: str | int  # what Ghidra has, e.g. "[9][400]" for an array, 399 for an enum constant
  expression: str  # what to write instead, e.g. "[9][MAP_SIZE]", "MAP_SIZE - 1"


@dataclass
class VariableSize:
  """A type whose size depends on a build option, because it holds an array or another type that does."""
  unless: str  # when the size is not the one Ghidra has, e.g. "MAP_SIZE != 400"
  note: str = ""  # follows the size in the comment above the type, e.g. "with the original's MAP_SIZE"


@dataclass
class BinaryContext:
  hash: str = "HASH"
  abbreviation: str = "ABBREV"
  reccmp_binary: str = "BIN"


DEFAULT_BINARY_CONTEXT: BinaryContext = BinaryContext()

class Exporter(object):
  
  def __init__(self, template_path: str = DEFAULT_TEMPLATE_PATH, binary_context: BinaryContext = DEFAULT_BINARY_CONTEXT,
               transformation_rules: TransformationRules = TransformationRules(), file_rules = FileRules(),
               expose_original_methods: bool = False, includes_remapping: List[Tuple[str, str]] = [],
               includes_exclude_regex: List[str] = [],
               type_mapping: Dict[Tuple[str, str], Tuple[str, str]] = {},
               inject_forwards_in_files: Dict[str, List[Tuple[str, str]]] = {},
               exclude_files_regex: List[str] = [],
               inject_includes_in_files: Dict[str, List[str]] = {},
               zap_parameter_indices: Dict[int, Iterable[int]] = {},
               lifecycles: Lifecycles | None = None,
               omit_synthetic_functions: bool = False,
               constructed_instance_comment: str = "Constructed with arguments; see StructResolver::ConstructedInstance.",
               resolvers: bool = True,
               const_globals: Callable[[int], bool] = lambda address: False,
               aggregate_classes: Dict[str, str] = {},
               function_overrides: Dict[int, FunctionOverride] = {},
               omit_varargs: Callable[[Function], bool] = lambda f: False,
               array_bounds: Dict[str, SizeExpression] = {},
               enum_values: Dict[str, SizeExpression] = {},
               variable_sizes: Dict[str, VariableSize] = {}):
    """
    lifecycles: constructors and destructors of classes with global instances (skink.architecture.lifecycles).
      Their Constructor_* members become real constructors, their destructors real destructors, and globals
      constructed with arguments are declared as StructResolver::ConstructedInstance.
    omit_synthetic_functions: also leave the dynamic initializers and atexit destructors the compiler generates
      out of the namespace headers. Their bodies are never exported.
    resolvers: declare globals as struct resolvers, and functions in the .func.hpp files as function resolvers.
      When False, globals are plain extern declarations and the .func.hpp files hold only their includes.
    const_globals: tells for an address whether the global there is const, e.g. because it lies in a read-only section.
      Only used without resolvers.
    aggregate_classes: classes to declare without constructors, destructor and assignment operator, by namespace path
      in the program ("_HoldStrong::UI::MenuItem"), with a comment that says why ("" for none).
    function_overrides: additions to the declarations of functions in namespaces, by address.
    omit_varargs: tells for a function in a namespace whether to leave out the "..." Ghidra has in its signature.
    array_bounds: expressions for the bounds of array fields, by the path of the field in the program
      ("_HoldStrong::Map::TileMapState::GfxLayer"). The padding skink adds has a path as well ("...::padding_0xb").
    enum_values: expressions for enum constants, by path ("_HoldStrong::Map::MapConstants::MC_MAP_XY_LIMIT").
    variable_sizes: the classes, structs and unions that do not always have the size Ghidra has, by path. Their size
      is only asserted when they do.
    The headers have to get the macros in these expressions from elsewhere, such as a precompiled header or
    inject_includes_in_files. An expression is only used while Ghidra still has the original it replaces, and
    unused_size_expressions() lists the paths that were never used.
    """
    self.template_path = template_path
    self.binary_context = binary_context
    # self.transformation_rules = transformation_rules
    self.esci: Context = EXPORT_SETTINGS_CLASS_INCLUDE.copy() # type: ignore
    self.esci.location_rules.transformation_rules = transformation_rules.copy() # type: ignore
    self.esci.include.remap += includes_remapping
    self.esci.include.exclude += includes_exclude_regex
    self.esci.include.exclude_use_regex = True
    self.esci.function_rules.zap_parameter_indices.update(zap_parameter_indices)
    # self.esci.class_rules.export_constructor = True # we handle this ourselves...
    for old, new in type_mapping.items():
      self.esci.type_rules.type_mapping[old] = new
    # self.escsf: Context = EXPORT_SETTINGS_CLASS_SHIM_FILENAME.copy() # type: ignore
    # self.escsf.location_rules.transformation_rules = transformation_rules.copy() # type: ignore
    self.expose_original_methods = expose_original_methods
    self.inject_forwards_in_files = inject_forwards_in_files
    self.exclude_files_regex: List[re.Pattern] = [re.compile(excl) for excl in exclude_files_regex]
    self.inject_includes_in_files = inject_includes_in_files
    self.zap_parameter_indices = zap_parameter_indices
    self.lifecycles = lifecycles
    self.omit_synthetic_functions = omit_synthetic_functions
    self.constructed_instance_comment = constructed_instance_comment
    self.resolvers = resolvers
    self.const_globals = const_globals
    self.aggregate_classes = aggregate_classes
    self.function_overrides = function_overrides
    self.omit_varargs = omit_varargs
    self.array_bounds = array_bounds
    self.enum_values = enum_values
    self.variable_sizes = variable_sizes
    self._used_size_expressions: set[str] = set()

  # --- constructors and destructors (see skink.architecture.lifecycles) ---

  def _lifecycle(self, namespace: str) -> ClassLifecycle | None:
    if not self.lifecycles:
      return None
    return self.lifecycles.for_class(namespace)

  @staticmethod
  def _function_address(f: Function) -> int:
    return f.f.locations[0].physicalLocation.address.absoluteAddress

  @staticmethod
  def _member_kind(lifecycle: ClassLifecycle | None, address: int) -> str:
    """'constructor', 'destructor' or 'method'"""
    if lifecycle:
      if address in lifecycle.constructors:
        return "constructor"
      if address == lifecycle.destructor_member:
        return "destructor"
    return "method"

  @staticmethod
  def _member_declaration(class_name: str, kind: str, return_type: str, name: str, parameters: List[str]) -> str:
    if kind == "constructor":
      explicit = "explicit " if len(parameters) == 1 and parameters[0] != "..." else ""
      return f"{explicit}{class_name}({', '.join(parameters)});"
    if kind == "destructor":
      return f"~{class_name}();"
    return f"{return_type} {name}({', '.join(parameters)});"

  @staticmethod
  def _default_constructor_declaration(class_name: str, lifecycle: ClassLifecycle | None) -> str:
    if not lifecycle or lifecycle.default_constructor == DEFAULT_UNCHANGED:
      return f"{class_name}() {{}};"
    return {
      DEFAULT_NONE: "",
      DEFAULT_INLINE: f"{class_name}() {{}}",
      DEFAULT_DECLARED: f"{class_name}();",
    }[lifecycle.default_constructor]

  @staticmethod
  def _destructor_declaration(class_name: str, lifecycle: ClassLifecycle | None) -> str:
    if lifecycle and lifecycle.without_initializer:
      return ""
    if not lifecycle or not lifecycle.is_converted():
      return f"~{class_name}() {{}};"
    return {
      DESTRUCTOR_NONE: "",
      DESTRUCTOR_MEMBER: "",
      DESTRUCTOR_INLINE: f"~{class_name}() {{}}",
      DESTRUCTOR_DECLARED: f"~{class_name}();",
    }[lifecycle.destructor]

  def _body_functions(self, c: Class) -> List[Function]:
    """The members to write bodies for: the methods, and the constructor once it is a real one."""
    funcs = list(c.functions(self.esci))
    if c.constructor and c.constructor not in funcs         and self._member_kind(self._lifecycle(c.ns), self._function_address(c.constructor)) == "constructor":
      funcs.insert(0, c.constructor)
    return funcs

  def _struct_lifecycle(self, s: Struct) -> Dict[str, Any] | None:
    """
    The constructor and destructor declarations of a struct without functions in Ghidra: a class whose empty
    constructor and destructor the original linker folded into other functions.
    """
    p = s.s.properties.additionalProperties
    lifecycle = self._lifecycle(self._type_path(p))
    if not lifecycle or lifecycle.without_initializer:
      return None
    name = sanitize_name(s.name)
    declarations = [d for d in (self._default_constructor_declaration(name, lifecycle),
                                self._destructor_declaration(name, lifecycle)) if d]
    names = self.lifecycles.function_names if self.lifecycles else {}
    folded = [names[a] for a in (lifecycle.constructor_folded_into, lifecycle.destructor_folded_into) if a in names]
    return {"declarations": declarations, "folded_into": folded}

  def _function_override(self, f: Function) -> FunctionOverride:
    return self.function_overrides.get(self._function_address(f), FunctionOverride())

  def _namespaced_function_parameters(self, f: Function) -> List[str]:
    types = self._function_override(f).parameter_types
    varargs = f.has_varargs() and not self.omit_varargs(f)
    return [f"{types.get(i, type_name)} {sanitize_name(name)}"
            for i, (type_name, name) in enumerate(f.parameters(ctx=self.esci))] + (["..."] * varargs)

  def _global_declaration(self, address: int, type_name: str, name: str) -> str:
    """"int[3]" and "x" give "int x[3]"."""
    base, bracket, bounds = type_name.partition("[")
    const = " const" if self.const_globals(address) else ""
    return f"{base.strip()}{const} {name}{bracket}{bounds}"

  # --- sizes that depend on a build option ---

  @staticmethod
  def _type_path(properties: Any) -> str:
    return "::".join([x for x in properties.location.split("/") if x] + [properties.name])

  def _size_expression(self, expressions: Dict[str, SizeExpression], path: str, value: str | int) -> str | None:
    e = expressions.get(path)
    if not e:
      return None
    if e.original != value:
      logging.warning(f"{path} is {value} instead of {e.original}, so its expression is not used: {e.expression}")
      return None
    self._used_size_expressions.add(path)
    return e.expression

  def _fields(self, s: Struct | Union) -> List[Dict[str, Any]]:
    path = self._type_path(s.s.properties.additionalProperties)
    fields = []
    for declaration, offset, length in s.export_field_declarations_with_offsets_and_lengths(self.esci):
      array = re.fullmatch(r"(.*?(\w+))((?:\[\d+\])+)", declaration)
      if array:
        bounds = self._size_expression(self.array_bounds, f"{path}::{array[2]}", array[3])
        declaration = array[1] + (bounds or array[3])
      fields.append({"string": declaration, "offset": offset, "length": length})
    return fields

  def _enum_fields(self, e: Enum) -> List[Dict[str, Any]]:
    p = e.er.properties.additionalProperties
    path = self._type_path(p)
    return [{"name": sanitize_name(key), "value": value,
             "expression": self._size_expression(self.enum_values, f"{path}::{key}", value)}
            for key, value in p.constants.items()]

  def _variable_size(self, s: Struct | Union) -> Dict[str, str]:
    path = self._type_path(s.s.properties.additionalProperties)
    variable = self.variable_sizes.get(path)
    if not variable:
      return {"size_guard": "", "size_note": ""}
    self._used_size_expressions.add(path)
    return {"size_guard": f"{variable.unless} || ", "size_note": f" {variable.note}".rstrip()}

  def unused_size_expressions(self) -> List[str]:
    """The paths in array_bounds, enum_values and variable_sizes that no exported header has used."""
    paths = self.array_bounds.keys() | self.enum_values.keys() | self.variable_sizes.keys()
    return sorted(paths - self._used_size_expressions)

  def _is_synthetic(self, f: Function) -> bool:
    return bool(self.lifecycles) and self._function_address(f) in self.lifecycles.synthetic_functions  # type: ignore

  def export_addresses(self, objects: Iterable[BasicResult], ignore_switch_data = True, filter_labelled = False, include_address = lambda addr: True):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("AddressesH.j2")

      addrs: Dict[int, List[str]] = {}
      
      for obj in objects:
        ruleId = obj.ruleId
        if ruleId == "DEFINED_DATA" and isinstance(obj, DefinedDataResult):
          for l in obj.locations:
            addr = l.physicalLocation.address.absoluteAddress
            if addr == 0 or (include_address and not include_address(addr)):
              continue
            name = obj.properties.additionalProperties.name
            location = transform_location(obj.properties.additionalProperties.location.replace("::", "/"), self.esci)
            if location != "/" and location.endswith("/"):
              location = location[:-1]
            if addr not in addrs:
              addrs[addr] = []
            comment = f"type: {location}/{name}"
            if not comment in addrs[addr]:
              addrs[addr].append(comment)
        elif ruleId == "SYMBOLS" and isinstance(obj, SymbolResult):
          for l in obj.locations:
            addr = l.physicalLocation.address.absoluteAddress
            if addr == 0 or (include_address and not include_address(addr)):
              continue
            name = obj.properties.additionalProperties.name
            location = transform_location(obj.properties.additionalProperties.location.replace("::", "/"), self.esci)
            if location.endswith("/"):
              location = location[:-1]
            if ignore_switch_data and (name.startswith("switch") or location.startswith("switch") or name.startswith("case_")):
              continue
            if addr not in addrs:
              addrs[addr] = []
            comment = f"label: {name}"
            if not comment in addrs[addr]:
              addrs[addr].append(comment)
            comment = f"location: {location}"
            if not comment in addrs[addr]:
              addrs[addr].append(comment)
        elif ruleId == "FUNCTIONS" and isinstance(obj, FunctionResult):
          for l in obj.locations:
            addr = l.physicalLocation.address.absoluteAddress
            if addr == 0 or (include_address and not include_address(addr)):
              continue
            name = obj.properties.additionalProperties.name
            #if ignore_switch_data and (name.startswith("switch")):
              #continue
            if addr not in addrs:
              addrs[addr] = []
            comment = f"type: function"
            if not comment in addrs[addr]:
              addrs[addr].append(comment)

      entries = [{"address": addr, "comments": sorted(comments)} for addr, comments in addrs.items() if len(comments) > 0]
      if filter_labelled:
        entries = [entry for entry in entries if entry["comments"][0].startswith("label: ")]
      entries = sorted(entries, key=lambda entry: entry["address"])
      
      return ExportContents(path=f"precomp/addresses-{self.binary_context.abbreviation}-{self.binary_context.hash}.hpp",
                            contents=template.render({
                              "context": self.binary_context,
                              "addresses": entries,
                              "use_pch": False,
                            }),
                            no_touch=True)

  def _inject_includes(self, includes: Collection[str], path: str):
    if path in self.inject_includes_in_files:
      for include in self.inject_includes_in_files[path]:
        if include:
          if include not in includes:
            yield include


  def export_class_header(self, c: Class):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("ClassH.j2")

      if not c.structure:
        raise Exception(f"no structure for class {c.namespace()}, which could mean struct and class are in a different namespace")
      
      dstfolder = f"{c.location(ctx=self.esci)}"      
      dst = f"{dstfolder}/{c.name}.hpp"      
      namespace = c.namespace(ctx=self.esci)

      includes = OrderedSet[str]()
      if dst in self.inject_forwards_in_files:
        for forwards, _ in self.inject_forwards_in_files[dst]:
          includes.append(forwards)
      includes += self._inject_includes(includes, dst)
      includes += c.structure.includes(self.esci)
      for m in c.functions(self.esci):
        includes += list(m.includes(self.esci))
      if c.constructor:
        includes += list(c.constructor.includes(self.esci))

      while dst in includes:
        includes.remove(dst)

      usings = includes.copy()
      if dst in self.inject_forwards_in_files:
        for forwards, _ in self.inject_forwards_in_files[dst]:
          usings.remove(forwards)

      lifecycle = self._lifecycle(c.ns)

      methods = [{
        "returnType": f.return_type(ctx=self.esci)[0],
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": [f"{type_name} {sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)] + (["..."] * f.has_varargs()),
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
      } for f in c.functions(self.esci)]
      for m in methods:
        m["declaration"] = self._member_declaration(c.name, self._member_kind(lifecycle, m["address"]),
                                                    m["returnType"], m["name"], m["parameters"])

      constructor = None
      if c.constructor:
        constructor = {
          "returnType": c.constructor.f.properties.additionalProperties.ret.typeName,
          "name": sanitize_name(c.constructor.name.split("::")[-1]), # split if necessary (mistake in export)
          "parameters": [f"{param.typeName} {sanitize_name(param.name)}" for param in c.constructor.f.properties.additionalProperties.params if param.name != "this"],
        }
        kind = self._member_kind(lifecycle, self._function_address(c.constructor))
        constructor["converted"] = kind != "method"
        constructor["declaration"] = self._member_declaration(c.name, kind, constructor["returnType"],
                                                              constructor["name"], constructor["parameters"])

      fields = self._fields(c.structure)

      contents = template.render({
        "use_pch": False,
        "include_paths": sorted(includes),
        "using_paths": usings,
        "namespace_path": namespace,
        "class_name": f"{c.name}",
        "struct_name": f"{c.name}",
        "fields": fields,
        "class_size": c.structure.s.properties.additionalProperties.size,
        **self._variable_size(c.structure),
        "methods": methods,
        "constructor": constructor,
        "default_constructor_declaration": self._default_constructor_declaration(c.name, lifecycle),
        "destructor_declaration": self._destructor_declaration(c.name, lifecycle),
        "is_aggregate": c.ns in self.aggregate_classes,
        "aggregate_comment": textwrap.wrap(self.aggregate_classes.get(c.ns, ""), 102),
        "expose_original_methods": self.expose_original_methods,
        "is_singleton": c.singleton != None,
        "singleton_name": f"DAT_{c.name}", # TODO: probably almost always correct?
        "singleton_address": c.singleton.defined_data.address() if c.singleton else 0,
        "context": self.binary_context,
        "ifdef_expose_original": self.esci.macro_rules.ifdef_expose_original,
      })

      return ExportContents(path=dst, contents=contents)
  
  def export_class_body(self, c: Class):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("ClassCPP.j2")


      if not c.structure:
        raise Exception()
      
      includes = OrderedSet[str]()
      for m in c.functions(self.esci):
        includes += list(m.includes(self.esci))
      dst = f"{c.location(ctx=self.esci)}/{c.name}.cpp"
      includes += self._inject_includes(includes, dst)

      lifecycle = self._lifecycle(c.ns)
      methods = [{
        "returnType": f.return_type(ctx=self.esci)[0], 
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": [f"{type_name} {sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)] + (["..."] * f.has_varargs()),
        "parameter_names": [f"{sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)] + (["..."] * f.has_varargs()),
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
        "kind": self._member_kind(lifecycle, self._function_address(f)),
      } for f in self._body_functions(c)]

      contents = template.render({
        "context": self.binary_context,
        "include_paths": sorted(includes) + [f"{c.location(ctx=self.esci)}/{c.name}.hpp"],
        "using_paths": sorted(includes),
        "namespace_path": c.namespace(ctx=self.esci),
        "class_name": f"{c.name}",
        "class_size": c.structure.s.properties.additionalProperties.size,
        "methods": methods,
      })

      return ExportContents(path=dst, contents=contents, no_touch=False)
  
  def export_class_body_method(self, c: Class, f: Function):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("ClassCPP.j2")


      if not c.structure:
        raise Exception()
      
      includes = OrderedSet[str]()
      includes += list(f.includes(self.esci))

      f_fixed_name = f.name.split("::")[-1]
      dst = f"{c.location(ctx=self.esci)}/{c.name}/{sanitize_name(f_fixed_name)}.cpp"
      includes += self._inject_includes(includes, dst)

      methods = [{
        "returnType": f.return_type(ctx=self.esci)[0], 
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": [f"{type_name} {sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)],
        "parameter_names": [f"{sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)],
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
        "kind": self._member_kind(self._lifecycle(c.ns), self._function_address(f)),
      }]

      contents = template.render({
        "context": self.binary_context,
        "include_paths": sorted(includes) + [f"{c.location(ctx=self.esci)}/{c.name}.hpp"],
        "using_paths": sorted(includes),
        "namespace_path": c.namespace(ctx=self.esci),
        "class_name": f"{c.name}",
        "class_size": c.structure.s.properties.additionalProperties.size,
        "methods": methods,
      })

      return ExportContents(path=dst, contents=contents, no_touch=False)
   
  def export_class_header_funcfile(self, c: Class):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("ClassFunc.j2")


      if not c.structure:
        raise Exception()
      
      includes = OrderedSet[str]()
      for m in c.functions(self.esci):
        includes += list(m.includes(self.esci))

      dst = f"{c.location(ctx=self.esci)}/{c.name}.func.hpp"
      includes += self._inject_includes(includes, dst)
      
      lifecycle = self._lifecycle(c.ns)
      funcs = list(c.functions(self.esci))
      if c.constructor and self.esci.class_rules.export_constructor:
        funcs.append(c.constructor)
      # a constructor or destructor has no address to take, so no resolver
      funcs = [f for f in funcs if self._member_kind(lifecycle, self._function_address(f)) == "method"]
      ctor = c.constructor
      if ctor and self._member_kind(lifecycle, self._function_address(ctor)) != "method":
        ctor = None

      methods = [{
        "returnType": f.return_type(ctx=self.esci)[0], 
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": [f"{type_name} {sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)] + (["..."] * f.has_varargs()),
        "parameter_names": [f"{sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)],
        "parameter_types": [f"{type_name}" for type_name, name in f.parameters(ctx=self.esci)] + (["..."] * f.has_varargs()),
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
      } for f in funcs]

      contents = template.render({
        "context": self.binary_context,
        "include_paths": sorted(includes) + [f"{c.location(ctx=self.esci)}/{c.name}.hpp"],
        "using_paths": sorted(includes),
        "resolvers": self.resolvers,
        "namespace_path": f"{c.structure.namespace(ctx=self.esci)}::{c.name}_Func",
        "class_name": f"{c.name}",
        "class_size": c.structure.s.properties.additionalProperties.size,
        "methods": methods,
        "constructor": {
          "returnType": ctor.f.properties.additionalProperties.ret.typeName,
          "name": sanitize_name(ctor.name.split("::")[-1]), # split if necessary (mistake in export)
          "parameters": [f"{param.typeName} {sanitize_name(param.name)}" for param in ctor.f.properties.additionalProperties.params if param.name != "this"],
          "parameter_names": [f"{sanitize_name(name)}" for type_name, name in ctor.parameters(ctx=self.esci)],
          "parameter_types": [f"{type_name}" for type_name, name in ctor.parameters(ctx=self.esci)] + (["..."] * ctor.has_varargs()),
          "address": ctor.f.locations[0].physicalLocation.address.absoluteAddress,
        } if ctor else None,
        # kept above the other resolvers when the constructor became a real one, as the headers always had it
        "constructor_comment": c.constructor is not None,
      })

      return ExportContents(path=dst, contents=contents, no_touch=False)

  def is_excluded_file(self, path: str):
    for excl in self.exclude_files_regex:
      if excl.search(path):
        return True
    return False

  def export_class(self, c: Class, export_bodies: bool = True) -> List[ExportContents]:
    dst = f"{c.location(ctx=self.esci)}/{c.name}.hpp"
    if self.is_excluded_file(dst):
      return []
    forwards = []
    if dst in self.inject_forwards_in_files:
      for forward_path, contents in self.inject_forwards_in_files[dst]:
        forwards.append(ExportContents(path=forward_path, contents = contents, no_touch = True))

    if not export_bodies:
      return [
        self.export_class_header(c),
        self.export_class_header_funcfile(c),
      ] + forwards
    if self.esci.file_rules.one_file_per_method:
      return [
        self.export_class_header(c),
        self.export_class_header_funcfile(c),
        *[self.export_class_body_method(c, f) for f in self._body_functions(c)],
      ] + forwards
    return [
      self.export_class_header(c),
      self.export_class_header_funcfile(c),
      self.export_class_body(c),
    ] + forwards
    
  def export_struct(self, s: Struct):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    dst = f"{s.location(ctx=self.esci)}/{s.name}.hpp"
    if self.is_excluded_file(dst):
      return None
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("StructH.j2")

      includes = OrderedSet(s.includes(self.esci))
      includes += self._inject_includes(includes, dst)

      fields = self._fields(s)
      
      contents = template.render({
        "use_pch": False,
        "include_paths": sorted(includes),
        "using_paths": sorted(includes),
        "namespace_path": s.namespace(ctx=self.esci),
        "struct_name": sanitize_name(s.name),
        "struct_size": s.s.properties.additionalProperties.size,
        **self._variable_size(s),
        "fields": fields,
        "lifecycle": self._struct_lifecycle(s),
      })
    
      return ExportContents(path=dst, contents=contents)

  def export_struct_singleton(self, s: Struct):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("StructH.j2")

      includes = OrderedSet(s.includes(self.esci))

      dst = f"{s.location(ctx=self.esci)}/{s.name}.hpp"
      includes += self._inject_includes(includes, dst)

      fields = self._fields(s)
      
      contents = template.render({
        "use_pch": False,
        "include_paths": sorted(includes),
        "using_paths": sorted(includes),
        "namespace_path": s.namespace(ctx=self.esci),
        "struct_name": sanitize_name(s.name),
        "struct_size": s.s.properties.additionalProperties.size,
        **self._variable_size(s),
        "fields": fields,
        "is_singleton": True,
        "singleton_name": f"DAT_{s.name}", # TODO: probably almost always correct?
        "singleton_address": s.singleton.defined_data.address() if s.singleton else 0,
        "context": self.binary_context,
        "ifdef_expose_original": self.esci.macro_rules.ifdef_expose_original,
      })
    
      return ExportContents(path=dst, contents=contents)


  def export_union(self, u: Union):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    dst = f"{u.location(ctx=self.esci)}/{u.name}.hpp"
    if self.is_excluded_file(dst):
      return
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("UnionH.j2")

      includes = OrderedSet(u.includes(self.esci))

      includes += self._inject_includes(includes, dst)

      fields = self._fields(u)
      
      contents = template.render({
        "use_pch": False,
        "include_paths": sorted(includes),
        "using_paths": sorted(includes),
        "namespace_path": u.namespace(ctx=self.esci),
        "union_name": sanitize_name(u.name),
        "union_size": u.s.properties.additionalProperties.size,
        **self._variable_size(u),
        "fields": fields,
      })
    
      return ExportContents(path=dst, contents=contents)

  def export_enum(self, e: Enum, hexvalue: bool = False):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    dst = f"{e.location(ctx=self.esci)}/{e.name}.hpp"
    if self.is_excluded_file(dst):
      return
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template1 = env.get_template("EnumH.j2")

      namespace_path = e.namespace(ctx=self.esci)

      fields = self._enum_fields(e)
      name = e.er.properties.additionalProperties.name
      type = e.er.properties.additionalProperties.base
      contents = template1.render({
        "use_pch": False,
        "namespace_path": namespace_path,
        "name": sanitize_name(name),
        "type": type,
        "fields": fields,
        "hexvalue": hexvalue,
      })
      return ExportContents(path=dst, contents=contents)

  def export_enum_typedef(self, e: Enum):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    dst = f"{e.location(ctx=self.esci)}/{e.name}.hpp"
    if self.is_excluded_file(dst):
      return
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template1 = env.get_template("EnumTypedefH.j2")

      namespace_path = e.namespace(ctx=self.esci)
      loc = f"{e.location(ctx=self.esci)}/{e.name}"
      refloc = loc
      for ending in SUFFICES:
        if loc.endswith(ending):
          refloc = loc[:-len(ending)]
          break
      includes = [f"{refloc}.hpp"] # not necessary!
      includes += self._inject_includes(includes, dst)

      name = e.er.properties.additionalProperties.name
      size = e.er.properties.additionalProperties.size
      type_size = -1
      type = "int"
      if size == 4:
        type = "int"
        type_size = 4
      elif size == 2:
        type = "short"
        type_size = 2
      elif size == 1:
        type = "char"
        type_size = 1
      contents = template1.render({
        "include_paths": includes,
        "use_pch": False,
        "namespace_path": namespace_path,
        "name": sanitize_name(name),
        "type": type,
        "type_size": type_size,
      })
      return ExportContents(path=dst, contents=contents)

  def export_sized_enum(self, e: Enum) -> List[ExportContents]:
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template1 = env.get_template("SizedEnum_CPP03_H.j2")

      namespace_path = e.namespace(ctx=self.esci)

      fields = self._enum_fields(e)
      name = e.er.properties.additionalProperties.name
      type = e.er.properties.additionalProperties.base
      size = e.er.properties.additionalProperties.size
      if size == 2:
        type = "short"
      elif size == 1:
        type = "char"
      path1 = f"{e.location(ctx=self.esci)}/{e.name}.hpp"
      contents1 = template1.render({
        "use_pch": False,
        "namespace_path": namespace_path,
        "name": sanitize_name(name),
        "type": type,
        "fields": fields,
        "size": size
      })

      return [ExportContents(path=path1, contents=contents1)]
    
  def export_function_signature(self, fs: FunctionSignature):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    dst = f"{fs.location(ctx=self.esci)}/{fs.name}.hpp"
    if self.is_excluded_file(dst):
      return
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template1 = env.get_template("FunctionSignatureH.j2")

      namespace_path = fs.namespace(ctx=self.esci)
      include_paths: OrderedSet[str] = OrderedSet[str]()
      include_paths += fs.includes(ctx=self.esci)

      include_paths += self._inject_includes(include_paths, dst)
      
      returnTypeName, returnTypeLocation = fs.return_type(ctx=self.esci)
      callingConvention = sanitize_calling_convention(fs.fsr.properties.additionalProperties.callingConventionName)

      # Function signature parameter names are the types...
      parameters = [f"{type_name} " for type_name, type_loc in fs.parameter_types(ctx=self.esci)]
      name = fs.fsr.properties.additionalProperties.name
      contents = template1.render({
        "include_paths": sorted(include_paths),
        "using_paths": sorted(include_paths),
        "use_pch": False,
        "namespace_path": namespace_path,
        "name": sanitize_name(name),
        "parameters": parameters,
        "returnTypeName": returnTypeName,
        "returnTypeLocation": returnTypeLocation,
        "callingConvention": callingConvention,
        # "type": type,
      })
      return ExportContents(path=dst, contents=contents)

  def export_typedef_raw(self, location, name, type, namespace_path, include_paths = [], using_paths = [], use_pch = False):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    dst = f"{location}/{name}.hpp"
    if self.is_excluded_file(dst):
      return
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template1 = env.get_template("TypedefH.j2")
      contents = template1.render({
        "include_paths": sorted(include_paths),
        "using_paths": sorted(include_paths),
        "use_pch": False,
        "namespace_path": namespace_path,
        "name": sanitize_name(name),
        "type": type,
        # "returnTypeLocation": typeLocation,
        # "type": type,
      })
      return ExportContents(path=dst, contents=contents)

  def export_typedef(self, td: Typedef):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    dst = f"{td.location(ctx=self.esci)}/{td.name}.hpp"
    if self.is_excluded_file(dst):
      return
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template1 = env.get_template("TypedefH.j2")

      namespace_path = td.namespace(ctx=self.esci)
      include_paths: OrderedSet[str] = OrderedSet[str]()
      include_paths += td.includes(ctx=self.esci)

      include_paths += self._inject_includes(include_paths, dst)
      
      typeName, typeLocation = td.type(ctx=self.esci)

      name = td.tr.properties.additionalProperties.name
      contents = template1.render({
        "include_paths": sorted(include_paths),
        "using_paths": sorted(include_paths),
        "use_pch": False,
        "namespace_path": namespace_path,
        "name": sanitize_name(name),
        "type": typeName,
        # "returnTypeLocation": typeLocation,
        # "type": type,
      })
      return ExportContents(path=dst, contents=contents)
  
  def export_namespaced_functions_header(self, ns: Namespace):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("NamespaceH.j2")

      dst = f"{ns.location(ctx=self.esci)}.hpp"

      includes = OrderedSet[str]()
      for f in ns.functions:
        includes += list(f.includes(self.esci))
      
      includes += self._inject_includes(includes, dst)

      functions = [{
        "returnType": f.return_type(ctx=self.esci)[0], 
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": self._namespaced_function_parameters(f),
        "prefix": f"{self._function_override(f).prefix} ".lstrip(),
        "suffix": f" {self._function_override(f).suffix}".rstrip(),
        "callingConvention": sanitize_calling_convention(f.f.properties.additionalProperties.callingConvention),
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
      } for f in ns.functions]

      contents = template.render({
        "use_pch": False,
        "context": self.binary_context,
        "include_paths": sorted(includes),
        "using_paths": sorted(includes),
        "namespace_path": ns.namespace(ctx=self.esci),
        "functions": functions,
        "ifdef_expose_original": self.esci.macro_rules.ifdef_expose_original,
      })

      # TODO: make Namespace fix location info just like classes
      return ExportContents(path=dst, contents=contents)
    
  def export_namespaced_functions_funcfile(self, ns: Namespace, reimplementation_unifier: str | None = None):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("NamespaceFunc.j2")

      includes = OrderedSet[str]()
      for f in ns.functions:
        includes += list(f.includes(self.esci))

      dst = f"{ns.location(ctx=self.esci)}.func.hpp"
      includes += self._inject_includes(includes, dst)

      functions = [{
        "returnType": f.return_type(ctx=self.esci)[0], 
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": self._namespaced_function_parameters(f),
        "callingConvention": sanitize_calling_convention(f.f.properties.additionalProperties.callingConvention),
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
        "reimplemented": reimplementation_unifier if reimplementation_unifier else "false",
      } for f in ns.functions]

      contents = template.render({
        "use_pch": False,
        "resolvers": self.resolvers,
        "context": self.binary_context,
        "include_paths": sorted(includes) + [
          f"{ns.location(ctx=self.esci)}.hpp"
        ],
        "using_paths": sorted(includes),
        "namespace_path": ns.namespace(ctx=self.esci),
        "functions": functions,
        "ifdef_expose_original": self.esci.macro_rules.ifdef_expose_original,
      })

      # TODO: make Namespace fix location info just like classes
      return ExportContents(path=dst, contents=contents)

  def export_namespaced_functions_body(self, ns: Namespace):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("NamespaceCPP.j2")

      includes = OrderedSet[str]()
      for f in ns.functions:
        includes += list(f.includes(self.esci))
      
      dst = f"{ns.location(ctx=self.esci)}.cpp"
      includes += self._inject_includes(includes, dst)

      functions = [{
        "returnType": f.return_type(ctx=self.esci)[0], 
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": [f"{type_name} {sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)],
        "parameter_names": [f"{sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)],
        "callingConvention": sanitize_calling_convention(f.f.properties.additionalProperties.callingConvention),
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
      } for f in ns.functions]

      contents = template.render({
        "use_pch": False,
        "context": self.binary_context,
        "include_paths": sorted(includes) + [
          f"{ns.location(ctx=self.esci)}.hpp"
        ],
        "using_paths": sorted(includes),
        "namespace_path": ns.namespace(ctx=self.esci),
        "functions": functions,
      })

      # TODO: make Namespace fix location info just like classes
      return ExportContents(path=f"{ns.location(ctx=self.esci)}.cpp", contents=contents, no_touch=False)

  def export_namespaced_function_body(self, ns: Namespace, f: Function):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("NamespaceCPP.j2")

      includes = OrderedSet[str]()
      includes += list(f.includes(self.esci))

      dst = f"{ns.location(ctx=self.esci)}/{sanitize_name(f.name.split("::")[-1])}.cpp"
      includes += self._inject_includes(includes, dst)

      functions = [{
        "returnType": f.return_type(ctx=self.esci)[0], 
        "name": sanitize_name(f.name.split("::")[-1]), # split if necessary (mistake in export)
        "parameters": [f"{type_name} {sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)],
        "parameter_names": [f"{sanitize_name(name)}" for type_name, name in f.parameters(ctx=self.esci)],
        "callingConvention": sanitize_calling_convention(f.f.properties.additionalProperties.callingConvention),
        "address": f.f.locations[0].physicalLocation.address.absoluteAddress,
      }]

      contents = template.render({
        "use_pch": False,
        "context": self.binary_context,
        "include_paths": sorted(includes) + [
          f"{ns.location(ctx=self.esci)}/{ns.name}.hpp"
        ],
        "using_paths": sorted(includes),
        "namespace_path": ns.namespace(ctx=self.esci),
        "functions": functions,
      })

      # TODO: make Namespace fix location info just like classes
      return ExportContents(path=dst, contents=contents, no_touch=False)


  def export_namespace(self, ns: Namespace, export_bodies: bool = True, reimplementation_unifier: str | None = None) -> List[ExportContents]:
    dst = f"{ns.location(ctx=self.esci)}.hpp"
    if self.is_excluded_file(dst):
      return []
    # the compiler generates the dynamic initializers and atexit destructors from the globals' definitions
    bodies = Namespace(ns.ns, [f for f in ns.functions if not self._is_synthetic(f)])
    if self.omit_synthetic_functions:
      ns = bodies
    if not export_bodies:
      return [
          self.export_namespaced_functions_header(ns),
          self.export_namespaced_functions_funcfile(ns, reimplementation_unifier),
      ]
    if self.esci.file_rules.one_file_per_function:
      return [
        self.export_namespaced_functions_header(ns),
        self.export_namespaced_functions_funcfile(ns, reimplementation_unifier),
        *[self.export_namespaced_function_body(ns, f) for f in bodies.functions],
      ]  
    return [
      self.export_namespaced_functions_header(ns),
      self.export_namespaced_functions_funcfile(ns, reimplementation_unifier),
      self.export_namespaced_functions_body(bodies),
    ]
  
  def export_helpers(self, dst_folder: str = "precomp"):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      return [
        ExportContents(path=f"{dst_folder}/assertion.h", contents=env.get_template("Helpers_Assertion.j2").render()),
        ExportContents(path=f"{dst_folder}/common.hpp", contents=env.get_template("Helpers_Common.j2").render()),
      ]
  
  def export_symbol(self, address: int, name: str, defined_data: DefinedDataResult, enum_type_name_override: str, destination: str, namespace: str):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("DefinedDataH.j2")

      dst = f"{destination}/{sanitize_name(name)}.hpp"

      type_name, type_loc = remap_type(type_name = defined_data.properties.additionalProperties.typeName, type_loc = defined_data.properties.additionalProperties.typeLocation, ctx=self.esci)
      
      includes = OrderedSet(includes_for_type_name_location(type_name,
                                                      type_loc,
                                                      ctx=self.esci))
      includes += self._inject_includes(includes, dst)

      full_type_name = type_name
      if type_loc and type_loc != "/":
        if not type_loc.endswith(".hpp") and not type_loc.endswith(".h"):
          type_loc = transform_location(type_loc, self.esci)
          if type_loc and type_loc != "/":        
            if not type_loc.endswith(".hpp") and not type_loc.endswith(".h"):
              full_type_name = f"{type_loc.replace('/', "::")}::{type_name}"

      if "[" in full_type_name:
        part_name = full_type_name[:full_type_name.index("[")]
        part_array = full_type_name[full_type_name.index("["):]
        full_type_name = f"{part_name} {part_array}"

      m = re.match("^([a-zA-Z0-9_]+)(.*)$", full_type_name)
      if m:
        if m[1] in TYPEDEFS_COMMON:
          full_type_name = f"{TYPEDEFS_COMMON[m[1]]}{m[2]}"

      contents = template.render({
        "use_pch": False,
        "include_paths": sorted(includes),
        "using_paths": sorted(includes),
        "namespace_path": namespace,
        "name": name,
        "type_name": type_name,
        "resolvers": self.resolvers,
        "declaration": self._global_declaration(address, type_name, name),
        "full_type_name": full_type_name if not enum_type_name_override else enum_type_name_override,
        # "create_global_annotation_helper": len(includes) > 0,
        "address": address,
        "context": self.binary_context,
        "constructed_instance": bool(self.lifecycles) and address in self.lifecycles.constructed_instances, # type: ignore
        "constructed_instance_comment": self.constructed_instance_comment,
      })
    
      return ExportContents(path=dst, contents=contents)

  def export_symbols(self, i: Iterable[Tuple[int, str, DefinedDataResult, str]], destination: str, namespace:str):
    return [self.export_symbol(address, name, defined_data, enum_type_name_override, destination, namespace) for address, name, defined_data, enum_type_name_override in i]

  def export_symbols_as_assembly(self, 
                                 i: Iterable[Tuple[int, str, DefinedDataResult, BasicDataTypeResult | None, bool]], 
                                 destination: str, 
                                 typedefs: Dict[Tuple[str, str], Tuple[str, str, str]] = {}, 
                                 typedef_func: Callable[[str, str, str], Tuple[str, str, str]] = (lambda x, y, z: (x, y, z))):
    if self.template_path != DEFAULT_TEMPLATE_PATH:
      raise Exception()
    anchor, *names = self.template_path.split(".")
    with path(anchor, *names) as p:
      env = template_environment(p)
      template = env.get_template("Symbol_ASM.j2")

      type_symbols = []
      for address, name, ddr, dtr, isClass in i:
        #if address != 14630172: #TODO: debug line, remove!
        #  continue
        prefix = ""
        prop = ddr.properties.additionalProperties
        type_name, type_loc = remap_type(type_name = prop.typeName, type_loc = prop.typeLocation, ctx=self.esci)
        type_loc, type_name = loc_name_to_loc_name(transform_location(type_loc, ctx=self.esci), type_name)
        if (type_loc, type_name) in typedefs:
          type_loc, type_name, prefix = typedefs[(type_loc, type_name)]
        type_loc, type_name, prefix = typedef_func(type_loc, type_name, prefix)
        primitive = prefix == ""
        if dtr:
          if dtr.message.text == "DT.Union":
            prefix = "union "
          elif dtr.message.text == "DT.Struct":
            prefix = "struct " if not isClass else "class "            
        if type_loc in ["/"]:
          primitive = True

        m_base_type = re.match("^([A-Za-z_0-9]+)(.*)$", type_name)
        assert m_base_type
        base_type = m_base_type.group(1)
        if base_type in TYPEDEFS_COMMON:
          type_name = TYPEDEFS_COMMON[base_type] + m_base_type.group(2)
          primitive = True
          type_loc = "/"
          prefix = ""

        if prefix:
          primitive = False
        if primitive:
          t = _parse_type(f"{prefix}{type_name}")
        else:
          t = _parse_type(f"{prefix}{'::'.join(loc_name_to_parts(type_loc, type_name))}")
        
        type_symbols.append((build_extern_symbol(t, address), address))

      contents = template.render({
        "type_symbols": type_symbols,
      })
    return ExportContents(path=f"{destination}", contents=contents, include_preamble=False)

  # def export_symbols_as_assembly(self, i: Iterable[Tuple[int, str, DefinedDataResult, BasicDataTypeResult | None, bool]], destination: str, namespace:str):
  #   if self.template_path != DEFAULT_TEMPLATE_PATH:
  #     raise Exception()
  #   anchor, *names = self.template_path.split(".")
  #   with path(anchor, *names) as p:
  #     env = template_environment(p)
  #     template = env.get_template("Symbol_ASM.j2")

  #     type_symbols = []
  #     for address, name, defined_data, dtr, isClass in i:
  #       type_name, type_loc = remap_type(type_name = defined_data.properties.additionalProperties.typeName, type_loc = defined_data.properties.additionalProperties.typeLocation, ctx=self.esci)
  #       full_type_name = type_name
  #       primitive = dtr is None
  #       ns = []
  #       if type_loc and type_loc != "/":
  #         if not type_loc.endswith(".hpp") and not type_loc.endswith(".h"):
  #           primitive = False
  #           type_loc = transform_location(type_loc, self.esci)
  #           if type_loc and type_loc != "/":        
  #             if not type_loc.endswith(".hpp") and not type_loc.endswith(".h"):
  #               full_type_name = f"{type_loc.replace('/', "::")}::{type_name}"
  #               ns = type_loc.replace('/', "::").split("::")

  #       if primitive:
  #         if type_name in PRIMITIVES:
  #           type_symbols.append((encode_extern_instance(PrimitiveType.from_name(type_name), address), address))
  #         elif type_name == "GUID":
  #           type_symbols.append((encode_extern_instance(StructType(ns = [], name=f"_{type_name}"), address), address))
  #         elif type_name == "void*":
  #           type_symbols.append((encode_extern_instance(PointerType(typ=PrimitiveType.from_name("void")), address), address))
  #         elif type_name.count("[") == 1:
  #           m = re.match("([A-Za-z]+)\\[([0-9]+)\\]", type_name)
  #           base_type = m.group(1)
  #           dim1_size = int(m.group(2))
  #           type_symbols.append((encode_extern_instance(ArrayType(element=PrimitiveType.from_name(base_type), count=dim1_size), address), address))
  #         else:
  #           raise Exception(f"type not in primitives list: {full_type_name}; {name}")
          
  #       else:
  #         if isClass:
  #           type_symbols.append((encode_extern_instance(ClassType(ns = ns, name=type_name), address), address))
  #         else:
  #           typ = dtr.message.text if dtr else ""
  #           if typ == "DT.Struct":
  #             type_symbols.append((encode_extern_instance(StructType(ns = ns, name=type_name), address), address))
  #           elif typ == "DT.Union":
  #             raise Exception("Union not yet implemented")
  #           else:
  #             raise Exception(f"unknown type {typ}: {hex(address)} {defined_data} {dtr}")

  #     contents = template.render({
  #       "type_symbols": type_symbols,
  #     })
  #   return ExportContents(path=f"{destination}/symbols.asm", contents=contents)
      