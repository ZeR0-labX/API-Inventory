"""Extract HTTP route declarations from Java and Go syntax trees.

The Java adapter indexes Spring mappings and type relationships. The Go
adapter follows local router bindings and emits registration candidates.
Both adapters preserve unresolved expressions for the reconciliation layer.

Author: Ethan Zeng
"""

import ast
import re

_FINAL_RE = re.compile(rb"\bfinal\b")
_SPRING_PREFIX = "org.springframework.web.bind.annotation."
_SPRING_KNOWN = frozenset({
    "Controller", "RestController", "RequestMapping", "GetMapping",
    "PostMapping", "PutMapping", "DeleteMapping", "PatchMapping",
})
_SPRING_QUALIFIED = {name: _SPRING_PREFIX + name for name in _SPRING_KNOWN}
_SPRING_QUALIFIED["Controller"] = "org.springframework.stereotype.Controller"
_SPRING_WILDCARDS = {name: full.rsplit(".", 1)[0] + ".*" for name, full in _SPRING_QUALIFIED.items()}

GIN_METHODS = "GET POST PUT PATCH HEAD OPTIONS DELETE CONNECT TRACE".split()
_GIN_ROUTE_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "Handle", "Any"})
_HTTP_ROUTE_METHODS = frozenset({"Handle", "HandleFunc"})

_PARSERS = {}


def walk_ast(node):
    """Yield named AST nodes in source order using an explicit depth-first stack."""
    stack = [node]
    while stack:
        item = stack.pop()
        yield item
        stack.extend(reversed(item.named_children))


def eval_string(node, constants):
    """Evaluate the supported subset of string expressions.

    Follow previously resolved constants and string concatenation, and return None for
    expressions that require runtime evaluation.
    """
    if node is None:
        return None
    raw = node.text.decode()
    node_type = node.type
    if node_type == "raw_string_literal" and raw.startswith("`"):
        return raw[1:-1]
    if node_type in {"string_literal", "interpreted_string_literal"}:
        try:
            return ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            return None
    if node_type == "binary_expression":
        operator = node.child_by_field_name("operator")
        if operator is not None and operator.text == b"+":
            left = eval_string(node.child_by_field_name("left"), constants)
            right = eval_string(node.child_by_field_name("right"), constants)
            return left + right if isinstance(left, str) and isinstance(right, str) else None
    if node_type == "parenthesized_expression" and node.named_children:
        return eval_string(node.named_children[0], constants)
    return constants.get(raw)


def join_paths(*paths):
    """Join route fragments at slash boundaries while retaining interior and final path syntax."""
    result = ""
    for path in paths:
        if path:
            result = result.rstrip("/") + "/" + path.lstrip("/")
    return result or "/"


def extract_java(root):
    """Extract Spring annotations and type declarations from a Java syntax tree.

    Resolve file-local constants here and defer inheritance and service ownership to the
    inventory layer.
    """
    imports = []
    imported_names = set()
    package = ""
    for child in root.named_children:
        if child.type == "import_declaration":
            text = child.text.decode()
            imports.append(text)
            parts = text.rstrip(";").split()
            if len(parts) >= 2 and parts[0] == "import" and parts[1] != "static":
                imported_names.add(parts[1])
        elif child.type == "package_declaration" and child.named_children:
            package = child.named_children[0].text.decode()

    declarations = []
    type_nodes = []
    for node in walk_ast(root):
        node_type = node.type
        if node_type == "field_declaration":
            if node.named_children and _FINAL_RE.search(node.named_children[0].text):
                parent_body = node.parent
                parent_type = parent_body.parent if parent_body is not None else None
                owner_node = parent_type.child_by_field_name("name") if parent_type is not None else None
                if owner_node is not None:
                    declarations.append((owner_node.text.decode(), node))
        elif node_type in {"class_declaration", "interface_declaration"}:
            type_nodes.append(node)

    constants, locals_by_type = {}, {}
    # Repeat until forward references among file-local constants stop resolving.
    for _ in range(len(declarations) + 1):
        previous = len(constants)
        for owner, declaration in declarations:
            local = locals_by_type.setdefault(owner, {})
            scope = constants | local
            for child in declaration.named_children:
                if child.type == "variable_declarator":
                    found = eval_string(child.child_by_field_name("value"), scope)
                    if isinstance(found, str):
                        name = child.child_by_field_name("name").text.decode()
                        local[name] = constants[owner + "." + name] = found
                        scope[name] = scope[owner + "." + name] = found
        if len(constants) == previous:
            break

    def spring_annotations(node):
        """Yield recognized Spring annotations after checking their qualified names or imports."""
        modifiers = next((n for n in node.named_children if n.type == "modifiers"), None)
        if modifiers is None:
            return
        for annotation in modifiers.named_children:
            name = annotation.child_by_field_name("name")
            if name is None:
                continue
            spelling = name.text.decode()
            short = spelling.rsplit(".", 1)[-1]
            full = _SPRING_QUALIFIED.get(short)
            if full and (spelling == full or (
                spelling == short and (full in imported_names or _SPRING_WILDCARDS[short] in imported_names)
            )):
                yield short, annotation

    def read_mapping(node, scope):
        """Read path and HTTP method conditions from a mapping annotation.

        Preserve unknown path values as unresolved candidates.
        """
        for name, annotation in spring_annotations(node):
            if not name.endswith("Mapping"):
                continue
            paths, methods = [""], [] if name == "RequestMapping" else [name[:-7].upper()]
            args = annotation.child_by_field_name("arguments")
            for arg in args.named_children if args else ():
                key = "value"
                if arg.type == "element_value_pair":
                    key = arg.child_by_field_name("key").text.decode()
                    arg = arg.child_by_field_name("value")
                items = arg.named_children if arg.type == "element_value_array_initializer" else [arg]
                if key in {"value", "path"}:
                    paths = [eval_string(item, scope) for item in items] or [""]
                elif key == "method":
                    methods = [item.text.decode().rsplit(".", 1)[-1] for item in items]
            return paths, methods, annotation.start_point.row + 1
        return None

    result = []
    for node in type_nodes:
        body = node.child_by_field_name("body")
        name_of_type = node.child_by_field_name("name").text.decode()
        scope = constants | locals_by_type.get(name_of_type, {})
        parents = []
        for child in node.named_children:
            if child.type in {"superclass", "super_interfaces", "extends_interfaces"}:
                for item in child.named_children:
                    for parent in item.named_children if item.type == "type_list" else [item]:
                        parents.append(parent.text.decode().split("<", 1)[0])
        methods = {}
        for member in body.named_children if body else ():
            if member.type == "method_declaration":
                name = member.child_by_field_name("name").text.decode()
                params = member.child_by_field_name("parameters")
                types = [p.child_by_field_name("type") for p in params.named_children]
                signature = name + "(" + ",".join(t.text.decode().rsplit(".", 1)[-1] if t else "..." for t in types) + ")"
                methods[signature] = read_mapping(member, scope)
        result.append(dict(name=name_of_type,
                           package=package, imports=imports, parents=parents,
                           controller=any(name in {"Controller", "RestController"}
                                          for name, _ in spring_annotations(node)),
                           mapping=read_mapping(node, scope), methods=methods,
                           line=node.start_point.row + 1))
    return result


def extract_go(root):
    """Extract registrations from Go function bodies using local router bindings.

    Recognize constructors and chained Gin groups, and retain typed parameters as unresolved
    receivers.
    """
    imports = {}
    constants = {}
    specs = []
    for child in root.named_children:
        if child.type == "import_declaration":
            for node in walk_ast(child):
                if node.type == "import_spec":
                    path = eval_string(node.child_by_field_name("path"), {})
                    if isinstance(path, str):
                        alias = node.child_by_field_name("name")
                        imports[alias.text.decode() if alias else path.split("/")[-1]] = path
        elif child.type == "const_declaration":
            specs.extend(n for n in child.named_children if n.type == "const_spec")

    gin = {alias for alias, path in imports.items() if path == "github.com/gin-gonic/gin"}
    http = {alias for alias, path in imports.items() if path == "net/http"}
    gin_types = {a + s for a in gin for s in (".Engine", ".RouterGroup", ".IRouter")}
    http_servemux = {a + ".ServeMux" for a in http}
    for method in GIN_METHODS:
        for alias in http:
            constants[alias + ".Method" + method.title()] = method

    def read_constants(node, scope):
        """Evaluate the names and expressions in one Go constant specification."""
        names = node.children_by_field_name("name")
        values = node.child_by_field_name("value")
        for name, expression in zip(names, values.named_children if values else ()):
            scope[name.text.decode()] = eval_string(expression, scope)

    for _ in range(len(specs) + 1):
        previous = constants.copy()
        for node in specs:
            read_constants(node, constants)
        if constants == previous:
            break

    routes = []
    for function in walk_ast(root):
        if function.type not in {"function_declaration", "method_declaration", "func_literal"}:
            continue
        scope, routers = constants.copy(), {}
        params = function.child_by_field_name("parameters")
        for param in params.named_children if params else ():
            kind = param.child_by_field_name("type")
            if kind:
                name = kind.text.decode().lstrip("*")
                if name in gin_types:
                    router_kind = "gin"
                elif name in http_servemux:
                    router_kind = "http"
                else:
                    continue
                # The type is known, but the caller can supply an arbitrary router prefix.
                for item in param.children_by_field_name("name"):
                    routers[item.text.decode()] = (router_kind, None)

        def resolve_router(expr):
            """Resolve a Go expression to a router kind and prefix.

            Follow constructors, local aliases, and chained groups within the current function.
            """
            if expr is None:
                return None
            expr_type = expr.type
            if expr_type == "identifier":
                raw = expr.text.decode()
                return routers.get(raw, ("http", "") if raw in http else None)
            if expr_type == "unary_expression" and expr.text.startswith(b"&"):
                return resolve_router(expr.child_by_field_name("operand"))
            if expr_type == "composite_literal":
                typ = expr.child_by_field_name("type")
                if typ is not None and typ.text.decode() in http_servemux:
                    return "http", ""
                return None
            if expr_type == "parenthesized_expression" and expr.named_children:
                return resolve_router(expr.named_children[0])
            if expr_type != "call_expression":
                return None
            callee = expr.child_by_field_name("function")
            if callee is None or callee.type != "selector_expression":
                return None
            receiver, method = split_selector(callee)
            alias = receiver.text.decode()
            if alias not in routers and alias in gin and method in {"New", "Default"}:
                return "gin", ""
            if alias not in routers and alias in http and method == "NewServeMux":
                return "http", ""
            router = resolve_router(receiver)
            if router and router[0] == "gin" and method == "Group":
                args = expr.child_by_field_name("arguments").named_children
                path = eval_string(args[0], scope) if args else None
                _, prefix = router
                if prefix is None or path is None:
                    return "gin", None
                return "gin", join_paths(prefix, path)
            return None

        def visit_node(node):
            """Walk one function body in source order.

            Restore bindings when leaving a block and analyze nested functions independently.
            """
            node_type = node.type
            if node_type == "func_literal":
                return
            if node_type == "block":
                saved_scope, saved_routers = scope.copy(), routers.copy()
                for child in node.named_children:
                    visit_node(child)
                scope.clear()
                scope.update(saved_scope)
                routers.clear()
                routers.update(saved_routers)
                return
            if node_type == "const_spec":
                read_constants(node, scope)
            elif node_type == "call_expression":
                callee = node.child_by_field_name("function")
                if callee is not None and callee.type == "selector_expression":
                    receiver, method = split_selector(callee)
                    router = resolve_router(receiver)
                    if router:
                        args = node.child_by_field_name("arguments").named_children
                        line = node.start_point.row + 1
                        if router[0] == "gin" and method in _GIN_ROUTE_METHODS:
                            # Gin Handle takes an explicit method before the path argument.
                            path_index = int(method == "Handle")
                            path = eval_string(args[path_index], scope) if len(args) > path_index else None
                            if method == "Any":
                                methods = GIN_METHODS
                            elif method == "Handle":
                                methods = [eval_string(args[0], scope) if args else None]
                            else:
                                methods = [method]
                            routes.append(("gin", methods, path, router[1], line))
                        elif router[0] == "http" and method in _HTTP_ROUTE_METHODS:
                            pattern = eval_string(args[0], scope) if args else None
                            routes.append(("http", [], pattern, router[1], line))
            for child in node.named_children:
                visit_node(child)
            if node_type in {"short_var_declaration", "assignment_statement", "var_spec"}:
                if node_type == "var_spec":
                    names = node.children_by_field_name("name")
                    right = node.child_by_field_name("value")
                else:
                    names = node.child_by_field_name("left").named_children
                    right = node.child_by_field_name("right")
                expressions = right.named_children if right else []
                bindings = [resolve_router(expr) for expr in expressions]
                for index, name in enumerate(names):
                    raw = name.text.decode()
                    if index < len(bindings) and bindings[index]:
                        routers[raw] = bindings[index]
                    elif node_type == "var_spec" and not expressions and (
                            typ := node.child_by_field_name("type")) and typ.text.decode() in http_servemux:
                        routers[raw] = ("http", "")
                    else:
                        routers[raw] = None
                    scope.pop(raw, None)

        body = function.child_by_field_name("body")
        if body:
            visit_node(body)
    return routes


def split_selector(node):
    """Return the receiver node and member name of a Go selector expression."""
    return node.child_by_field_name("operand"), node.child_by_field_name("field").text.decode()


def _get_parser(kind):
    """Return a cached Tree-sitter parser for the given source language."""
    parser = _PARSERS.get(kind)
    if parser is None:
        from tree_sitter import Language, Parser
        if kind == "java":
            import tree_sitter_java as grammar
        else:
            import tree_sitter_go as grammar
        parser = Parser(Language(grammar.language()))
        _PARSERS[kind] = parser
    return parser


def parse_source(kind, data):
    """Parse one source file with its Tree-sitter grammar.

    Return the first syntax error line or the adapter result for a valid syntax tree.
    """
    root = _get_parser(kind).parse(data).root_node
    if root.has_error:
        error = next((n for n in walk_ast(root) if n.is_error or n.is_missing), root)
        return {"error_line": error.start_point.row + 1}
    return extract_java(root) if kind == "java" else extract_go(root)
