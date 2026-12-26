from skink.architecture.lifecycles import (DEFAULT_DECLARED, DEFAULT_INLINE, DEFAULT_NONE, DEFAULT_UNCHANGED,
                                           DESTRUCTOR_DECLARED, DESTRUCTOR_INLINE, DESTRUCTOR_MEMBER, DESTRUCTOR_NONE,
                                           STUB_BODY, STUB_EMPTY, STUB_JUMP, STUB_RET, AtexitStub, StaticInitializer,
                                           build_lifecycles)

# a small program: globals 0x1000.. and the namespaces of their types and of the functions
GLOBALS = {
  0x1000: "Game::Menu", 0x1010: "Game::Menu",
  0x2000: "Game::Modal",
  0x3000: "Game::State",
  0x4000: "Game::Plain",
  0x5000: "Game::Sound",
  0x6000: "Game::Broken",
  0x7000: "Game::Text",
}
FUNCTIONS = {
  0x100: "Game::Menu",      # Menu::Constructor_Menu
  0x200: "Game::Modal",     # Modal::Constructor_Modal
  0x300: "Game::State",     # State::Constructor_State
  0x310: "Game::State",     # State::freeMemory, the destructor
  0x400: "Global::Init",    # Constructor_Empty: mov eax, ecx; ret
  0x500: "Global",          # DoNothing: ret
  0x600: "Game::Other",
  0x700: "Game::Text",
}


def lifecycles(inits, embedded=frozenset()):
  return build_lifecycles(inits, GLOBALS.get, FUNCTIONS.get, set(embedded), lambda a: f"F{a:x}")


def test_constructor_with_arguments_and_no_destructor():
  lc = lifecycles([
    StaticInitializer(address=0xa0, global_address=0x1000, constructor=0x100, has_arguments=True),
    StaticInitializer(address=0xa1, global_address=0x1010, constructor=0x100, has_arguments=True),
  ])
  menu = lc.for_class("Game::Menu")
  assert menu and menu.constructors == [0x100]
  assert menu.default_constructor == DEFAULT_NONE
  assert menu.destructor == DESTRUCTOR_NONE
  assert lc.constructed_instances == {0x1000, 0x1010}
  assert lc.synthetic_functions == {0xa0, 0xa1}
  assert lc.is_constructor(0x100)


def test_embedded_class_keeps_inline_default_constructor_and_inline_destructor():
  lc = lifecycles([StaticInitializer(address=0xb0, global_address=0x2000, constructor=0x200, has_arguments=True,
                                     atexit=AtexitStub(address=0xc0, kind=STUB_RET))],
                  embedded={"Game::Modal"})
  modal = lc.for_class("Game::Modal")
  assert modal and modal.default_constructor == DEFAULT_INLINE
  assert modal.destructor == DESTRUCTOR_INLINE
  assert lc.synthetic_functions == {0xb0, 0xc0}


def test_member_destructor_and_no_arguments():
  lc = lifecycles([StaticInitializer(address=0xb1, global_address=0x3000, constructor=0x300,
                                     atexit=AtexitStub(address=0xc1, kind=STUB_JUMP, global_address=0x3000, target=0x310))])
  state = lc.for_class("Game::State")
  assert state and state.destructor == DESTRUCTOR_MEMBER and state.destructor_member == 0x310
  assert lc.is_destructor(0x310)
  assert lc.constructed_instances == set()  # default constructed: StructResolver::Instance


def test_folded_empty_constructor_and_destructor():
  lc = lifecycles([StaticInitializer(address=0xb2, global_address=0x4000, constructor=0x400, constructor_is_empty=True,
                                     atexit=AtexitStub(address=0xc2, kind=STUB_EMPTY, global_address=0x4000, target=0x500))])
  plain = lc.for_class("Game::Plain")
  assert plain and plain.constructors == []
  assert plain.default_constructor == DEFAULT_DECLARED
  assert plain.destructor == DESTRUCTOR_DECLARED
  assert (plain.constructor_folded_into, plain.destructor_folded_into) == (0x400, 0x500)
  assert lc.function_names == {0x400: "F400", 0x500: "F500"}


def test_atexit_only_keeps_the_placeholder_constructor():
  lc = lifecycles([StaticInitializer(address=0xb3, global_address=None,
                                     atexit=AtexitStub(address=0xc3, kind=STUB_EMPTY, global_address=0x5000, target=0x500))])
  sound = lc.for_class("Game::Sound")
  assert sound and sound.default_constructor == DEFAULT_UNCHANGED
  assert sound.destructor == DESTRUCTOR_DECLARED


def test_destructor_folded_into_another_class():
  lc = lifecycles([StaticInitializer(address=0xb4, global_address=0x7000, constructor=0x700,
                                     atexit=AtexitStub(address=0xc4, kind=STUB_JUMP, global_address=0x7000, target=0x310))])
  text = lc.for_class("Game::Text")
  assert text and text.destructor == DESTRUCTOR_DECLARED and text.destructor_member is None


def test_classes_that_need_a_human_are_skipped():
  lc = lifecycles([
    # a stub with a body
    StaticInitializer(address=0xb5, global_address=0x6000, constructor=None,
                      atexit=AtexitStub(address=0xc5, kind=STUB_BODY)),
    # a constructor of another class
    StaticInitializer(address=0xb6, global_address=0x2000, constructor=0x600),
  ])
  assert lc.classes == {}
  assert lc.synthetic_functions == set()


def test_globals_disagreeing_about_the_destructor_are_skipped():
  lc = lifecycles([
    StaticInitializer(address=0xa0, global_address=0x1000, constructor=0x100,
                      atexit=AtexitStub(address=0xc0, kind=STUB_RET)),
    StaticInitializer(address=0xa1, global_address=0x1010, constructor=0x100),
  ])
  assert lc.for_class("Game::Menu") is None


def test_global_without_initializer_has_no_destructor():
  init = StaticInitializer(address=0xa0, global_address=0x1000, constructor=0x100)
  broken = StaticInitializer(address=0xb5, global_address=0x6000, constructor=None,
                             atexit=AtexitStub(address=0xc5, kind=STUB_BODY))
  types = ["Game::Menu", "Game::Broken", "Game::Plain"]
  lc = build_lifecycles([init, broken], GLOBALS.get, FUNCTIONS.get, global_types=types)
  assert lc.for_class("Game::Plain").without_initializer
  assert not lc.for_class("Game::Menu").without_initializer
  # skipped, but it has an initializer
  assert lc.for_class("Game::Broken") is None


def test_no_initializers_found_says_nothing_about_destructors():
  assert build_lifecycles([], GLOBALS.get, FUNCTIONS.get, global_types=["Game::Plain"]).classes == {}
