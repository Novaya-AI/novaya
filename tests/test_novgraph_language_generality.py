

# ── definitions under control flow are still module-level ──────────────────

def test_functions_defined_under_if_and_try_are_extracted():
    """FOUND BY INDEXING A REAL LIBRARY, not by reading the extractor. six.py
    produced 125 symbols and none of them was `iteritems` — one of the first
    things anyone would search that library for — because the walk was
    `for node in tree.body`, which sees only what is flush against the left
    margin.

    This is not an exotic shape. It is how a library writes a version shim, an
    optional-dependency fallback, or a platform branch, and every name it binds
    is real module API a caller reaches as `module.name`."""
    import ast
    import core.novgraph as cw
    src = (
        "import sys\n"
        "if sys.version_info[0] >= 3:\n"
        "    def iteritems(d):\n"
        "        return iter(d.items())\n"
        "else:\n"
        "    def iteritems(d):\n"
        "        return d.iteritems()\n"
        "try:\n"
        "    import ujson as json\n"
        "    class FastCodec:\n"
        "        pass\n"
        "except ImportError:\n"
        "    class FastCodec:\n"
        "        pass\n"
        "with open('x') as fh:\n"
        "    def written_under_with():\n"
        "        pass\n"
    )
    names = [n.name for n in cw._module_level(ast.parse(src).body)]
    assert "iteritems" in names
    assert "FastCodec" in names
    assert "written_under_with" in names
    # First wins: a shim defines the same name once per branch, and reporting
    # it twice makes the graph look like the library has two of them.
    assert names.count("iteritems") == 1
    assert names.count("FastCodec") == 1


def test_it_does_not_hoist_helpers_out_of_function_bodies():
    """A closure defined inside another function is a different thing, and
    hoisting those would bury the real surface in noise."""
    import ast
    import core.novgraph as cw
    src = ("def outer():\n"
           "    def inner():\n"
           "        pass\n"
           "    return inner\n")
    names = [n.name for n in cw._module_level(ast.parse(src).body)]
    assert names == ["outer"]


# ── definitions under control flow are still module-level ──────────────────

def test_functions_defined_under_if_and_try_are_extracted():
    """FOUND BY INDEXING A REAL LIBRARY, not by reading the extractor. six.py
    produced 125 symbols and none of them was `iteritems` — one of the first
    things anyone would search that library for — because the walk was
    `for node in tree.body`, which sees only what is flush against the left
    margin.

    This is not an exotic shape. It is how a library writes a version shim, an
    optional-dependency fallback, or a platform branch, and every name it binds
    is real module API a caller reaches as `module.name`. A graph that omits it
    answers "no match" with the same confidence it uses for a real answer.
    """
    import ast
    import core.novgraph as cw
    src = (
        "import sys\n"
        "if sys.version_info[0] >= 3:\n"
        "    def iteritems(d):\n"
        "        return iter(d.items())\n"
        "else:\n"
        "    def iteritems(d):\n"
        "        return d.iteritems()\n"
        "try:\n"
        "    class FastCodec:\n"
        "        pass\n"
        "except ImportError:\n"
        "    class FastCodec:\n"
        "        pass\n"
        "with open('x') as fh:\n"
        "    def written_under_with():\n"
        "        pass\n"
    )
    names = [n.name for n in cw._module_level(ast.parse(src).body)]
    assert "iteritems" in names
    assert "FastCodec" in names
    assert "written_under_with" in names
    # First wins: a shim defines the same name once per branch, and reporting
    # it twice makes the graph look like the library has two of them.
    assert names.count("iteritems") == 1
    assert names.count("FastCodec") == 1


def test_it_does_not_hoist_helpers_out_of_function_bodies():
    """A closure defined inside another function is a different thing, and
    hoisting those would bury the real surface in noise."""
    import ast
    import core.novgraph as cw
    src = ("def outer():\n"
           "    def inner():\n"
           "        pass\n"
           "    return inner\n")
    assert [n.name for n in cw._module_level(ast.parse(src).body)] == ["outer"]
