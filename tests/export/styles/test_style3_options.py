from types import SimpleNamespace

import pytest

from skink.architecture.classes.cls import Class
from skink.architecture.enums import Enum
from skink.architecture.functions.function import Function
from skink.architecture.lifecycles import ClassLifecycle
from skink.architecture.namespaces.namespace import Namespace
from skink.architecture.structs.struct import Struct
from skink.architecture.unions.union import Union
from skink.export.styles.style3.exporter import Exporter, FunctionOverride, SizeExpression, VariableSize
from skink.sarif.datatypes.DataTypeResult import DataTypeResult
from skink.sarif.datatypes.EnumResult import EnumResult
from skink.sarif.datatypes.UnionResult import UnionResult


@pytest.fixture
def ns(example_class_example_functions_fixture):
  return Namespace("A::B", [Function(f) for f in example_class_example_functions_fixture])


def declaration(contents: str, name: str) -> str:
  return next(line.strip() for line in contents.splitlines() if f" {name} (" in line)


def defined_data(type_name: str):
  return SimpleNamespace(properties=SimpleNamespace(additionalProperties=SimpleNamespace(typeName=type_name,
                                                                                         typeLocation="/")))


def test_destructor_declaration():
  assert Exporter._destructor_declaration("Menu", None) == "~Menu() {};"
  assert Exporter._destructor_declaration("Menu", ClassLifecycle(namespace="Menu", without_initializer=True)) == ""


def test_function_override(ns):
  plain = declaration(Exporter().export_namespaced_functions_header(ns).contents, "a")
  address = Exporter._function_address(ns.functions[0])
  override = FunctionOverride(prefix="__declspec(noreturn)", suffix="throw()", parameter_types={0: "GUID const*"})
  contents = Exporter(function_overrides={address: override}).export_namespaced_functions_header(ns).contents
  changed = declaration(contents, "a")
  assert changed.startswith("__declspec(noreturn) ") and changed.endswith(") throw();")
  assert "(GUID const* " in changed
  assert plain.endswith(");") and "GUID" not in plain


def test_omit_varargs(ns, monkeypatch):
  monkeypatch.setattr(Function, "has_varargs", lambda self: True)
  assert "...)" in declaration(Exporter().export_namespaced_functions_header(ns).contents, "a")
  exporter = Exporter(omit_varargs=lambda f: f.name == "a")
  contents = exporter.export_namespaced_functions_header(ns).contents
  assert "..." not in declaration(contents, "a")
  assert "...)" in declaration(contents, "b")


def test_function_resolvers(ns):
  assert "MACRO_FUNCTION_RESOLVER" in Exporter().export_namespaced_functions_funcfile(ns).contents
  assert "MACRO_FUNCTION_RESOLVER" not in Exporter(resolvers=False).export_namespaced_functions_funcfile(ns).contents


def test_globals():
  def export(exporter, address, type_name):
    return exporter.export_symbol(address, "x", defined_data(type_name), "", "Globals", "A").contents

  assert "MACRO_STRUCT_RESOLVER" in export(Exporter(), 0x1000, "int")
  exporter = Exporter(resolvers=False, const_globals=lambda address: address < 0x2000)
  assert "extern int const x;" in export(exporter, 0x1000, "int")
  contents = export(exporter, 0x2000, "int[3]")
  assert "extern int x[3];" in contents and "// A::x" in contents
  assert "StructResolver" not in contents


def array_type(kind: str, name: str = "Layers"):
  """A type with short tiles[9][400] at 0, 8 bytes nothing is known about, and char rows[400]"""
  def array(name, offset, length):
    return {"offset": offset, "length": length, "ordinal": 0, "field_name": "", "name": name, "location": "/",
            "type": {"kind": "array", "size": length, "count": 400, "name": name, "location": "/",
                     "subtype": {"kind": "base", "size": 1, "name": name.partition("[")[0], "location": "/"}}}
  return {"message": {"text": "DT"}, "ruleId": "DATATYPE", "properties": {"additionalProperties": {
    "packed": "false", "alignment": "1", "kind": kind, "size": 7608, "name": name, "location": "/A/B",
    "fields": {"tiles": array("short[9][400]", 0, 7200), "rows": array("char[400]", 7208, 400)}}}}


SIZES = dict(
  array_bounds={"A::B::Layers::tiles": SizeExpression("[9][400]", "[9][MAP_SIZE]"),
                "A::B::Layers::padding_0x1c20": SizeExpression("[8]", "[MAP_PADDING]")},
  variable_sizes={"A::B::Layers": VariableSize("MAP_SIZE != 400", "with a MAP_SIZE of 400")})


def exports():
  struct = Struct(DataTypeResult.from_dict(array_type("struct")))
  union = Union(UnionResult.from_dict(array_type("union")))
  cls = Class("A::B::Layers", [], structure=struct)
  return [lambda exporter: exporter.export_struct(struct),
          lambda exporter: exporter.export_union(union),
          lambda exporter: exporter.export_class_header(cls)]


@pytest.mark.parametrize("export", exports(), ids=["struct", "union", "class"])
def test_size_expressions(export):
  plain = export(Exporter()).contents
  assert "short tiles[9][400];" in plain and "[8];" in plain
  assert "// SIZE: 0x00001DB8\n" in plain and "(sizeof(Layers) == 7608, Layers);" in plain

  exporter = Exporter(**SIZES)
  contents = export(exporter).contents
  assert "short tiles[9][MAP_SIZE]; // 0x00000000 length: 7200" in contents
  assert "[MAP_PADDING]; // 0x00001C20 length: 8" in contents
  assert "char rows[400];" in contents
  assert "// SIZE: 0x00001DB8 with a MAP_SIZE of 400\n" in contents
  assert "static_assert_cpp98_obj(MAP_SIZE != 400 || sizeof(Layers) == 7608, Layers);" in contents
  assert exporter.unused_size_expressions() == []


def test_stale_size_expression(caplog):
  exporter = Exporter(array_bounds={"A::B::Layers::rows": SizeExpression("[401]", "[MAP_SIZE + 1]"),
                                    "A::B::Layers::gone": SizeExpression("[400]", "[MAP_SIZE]")})
  assert "char rows[400];" in exports()[0](exporter).contents
  assert "A::B::Layers::rows is [400] instead of [401]" in caplog.text
  assert exporter.unused_size_expressions() == ["A::B::Layers::gone", "A::B::Layers::rows"]


def test_enum_values():
  e = Enum(EnumResult.from_dict({"message": {"text": "DT.Enum"}, "ruleId": "DATATYPE", "properties": {
    "additionalProperties": {"size": 4, "base": "int", "name": "MapConstants", "location": "/A/B",
                             "constants": {"MC_WEST": 6, "MC_LAST": 399}}}}))
  assert "MC_LAST = 399 // 0x0000018F" in Exporter().export_enum(e).contents
  exporter = Exporter(enum_values={"A::B::MapConstants::MC_LAST": SizeExpression(399, "MAP_SIZE - 1")})
  for hexvalue in (False, True):
    contents = exporter.export_enum(e, hexvalue=hexvalue).contents
    assert "MC_LAST = MAP_SIZE - 1 // 0x0000018F" in contents
    assert f"MC_WEST = {'0x00000006' if hexvalue else 6}, // 0x00000006" in contents
  assert "_MC_LAST = MAP_SIZE - 1 // 0x0000018F" in exporter.export_sized_enum(e)[0].contents
