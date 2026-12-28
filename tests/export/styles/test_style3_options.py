from types import SimpleNamespace

import pytest

from skink.architecture.functions.function import Function
from skink.architecture.lifecycles import ClassLifecycle
from skink.architecture.namespaces.namespace import Namespace
from skink.export.styles.style3.exporter import Exporter, FunctionOverride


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
