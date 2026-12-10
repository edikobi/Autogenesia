# app/services/tree_sitter_parser.py
"""
Fault-tolerant Python parser based on Tree-sitter.

В отличие от стандартного ast.parse(), продолжает парсить код даже
при наличии синтаксических ошибок. Это критично для модификации
файлов, созданных с ошибками (например, `catch` вместо `except`).

Используется в FileModifier для:
- Поиска классов, методов, функций
- Определения границ (start_line, end_line)
- Работы с невалидным Python-кодом
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional, List, Tuple, Any, Dict
from enum import Enum
from pathlib import Path

logger = logging.getLogger(__name__)

# Ленивая инициализация Tree-sitter
_parser = None
_language = None

@dataclass
class MultiLanguageChunk:
    """Universal chunk for any language parsed by tree-sitter"""
    file_path: str
    kind: str  # "class", "function", "method", "interface", "struct", "imports", "file"
    name: str
    parent: Optional[str]  # Parent class/struct name for methods
    start_line: int
    end_line: int
    tokens: int
    content: str
    language: str  # "javascript", "typescript", "go", "java"
    signature: str = ""  # Normalized parameter/return signature for overloaded Java/TS methods


def _get_parser():
    """Ленивая инициализация Tree-sitter парсера."""
    global _parser, _language
    
    if _parser is None:
        try:
            import tree_sitter_python as tspython
            from tree_sitter import Language, Parser
            
            lang_data = tspython.language()
            if isinstance(lang_data, Language):
                _language = lang_data
            else:
                _language = Language(lang_data)
                
            _parser = Parser(_language)
            logger.debug("Tree-sitter parser initialized successfully")
        except ImportError as e:
            logger.warning(
                f"Tree-sitter not available: {e}. "
                "Install with: pip install tree-sitter tree-sitter-python"
            )
            raise
    
    return _parser, _language


# ============================================================================
# DATA STRUCTURES
# ============================================================================

class NodeType(Enum):
    """Типы узлов, которые мы ищем."""
    CLASS = "class_definition"
    FUNCTION = "function_definition"
    METHOD = "function_definition"  # В tree-sitter методы — те же function_definition
    DECORATED = "decorated_definition"
    ERROR = "ERROR"


@dataclass
class CodeSpan:
    """
    Границы кода в файле.
    
    Attributes:
        start_line: Начальная строка (1-indexed, как в AST)
        end_line: Конечная строка (inclusive)
        start_byte: Начальный байт
        end_byte: Конечный байт
    """
    start_line: int
    end_line: int
    start_byte: int = 0
    end_byte: int = 0
    
    @property
    def line_count(self) -> int:
        return self.end_line - self.start_line + 1


@dataclass
class ParsedImport:
    """Распарсенный импорт с позицией в файле."""
    text: str
    span: CodeSpan


@dataclass
class ParsedClass:
    """Распарсенный класс."""
    name: str
    span: CodeSpan
    methods: List['ParsedFunction'] = field(default_factory=list)
    decorators: List[str] = field(default_factory=list)
    decorator_spans: List[CodeSpan] = field(default_factory=list)  # Позиции декораторов для удаления
    has_errors: bool = False
    body_start_line: int = 0  # Первая строка тела класса
    indent: int = 0  # Отступ определения класса


@dataclass 
class ParsedFunction:
    """Распарсенная функция или метод."""
    name: str
    span: CodeSpan
    is_async: bool = False
    decorators: List[str] = field(default_factory=list)
    decorator_spans: List[CodeSpan] = field(default_factory=list)  # Позиции декораторов для удаления
    parent_class: Optional[str] = None  # Имя класса, если это метод
    has_errors: bool = False
    body_start_line: int = 0  # Первая строка тела (после def ...:)
    indent: int = 0  # Отступ определения функции


@dataclass
class ParseResult:
    """Результат парсинга файла."""
    classes: List[ParsedClass] = field(default_factory=list)
    functions: List[ParsedFunction] = field(default_factory=list)  # Top-level функции
    parsed_imports: List[ParsedImport] = field(default_factory=list)
    imports: List[str] = field(default_factory=list)  # Найденные импорты
    errors: List[Tuple[int, int, str]] = field(default_factory=list)  # (line, col, message)
    root_node: Any = None
    success: bool = True
    
    @property
    def has_errors(self) -> bool:
        return len(self.errors) > 0
    
    def get_class(self, name: str) -> Optional[ParsedClass]:
        """Находит класс по имени."""
        for cls in self.classes:
            if cls.name == name:
                return cls
        return None
    
    def get_function(self, name: str) -> Optional[ParsedFunction]:
        """Находит top-level функцию по имени."""
        for func in self.functions:
            if func.name == name:
                return func
        return None
    
    def get_method(self, class_name: str, method_name: str) -> Optional[ParsedFunction]:
        """Находит метод в классе."""
        cls = self.get_class(class_name)
        if cls:
            for method in cls.methods:
                if method.name == method_name:
                    return method
        return None

# ============================================================================
# MAIN PARSER CLASS
# ============================================================================

class FaultTolerantParser:
    """
    Fault-tolerant парсер Python-кода на основе Tree-sitter.
    
    Преимущества перед ast.parse():
    - Продолжает работать при синтаксических ошибках
    - Помечает ошибочные узлы, но строит дерево для остального кода
    - Позволяет находить классы/методы в частично невалидном коде
    
    Example:
        >>> parser = FaultTolerantParser()
        >>> result = parser.parse('''
        ... class MyClass:
        ...     def valid_method(self):
        ...         pass
        ...     
        ...     def broken_method(self):
        ...         catch Exception:  # Ошибка!
        ...             pass
        ... ''')
        >>> result.has_errors
        True
        >>> result.get_class("MyClass") is not None
        True  # Класс найден несмотря на ошибку!
        >>> len(result.get_class("MyClass").methods)
        2  # Оба метода найдены
    """
    
    def __init__(self):
        """Инициализирует парсер."""
        self._parser = None
        self._language = None
    
    def _ensure_parser(self):
        """Ленивая инициализация."""
        if self._parser is None:
            self._parser, self._language = _get_parser()
    
    def parse(self, source_code: str) -> ParseResult:
        """
        Парсит Python код и возвращает структурированную информацию.
        
        Args:
            source_code: Исходный код для парсинга
            
        Returns:
            ParseResult с информацией о классах, функциях, импортах и ошибках
        """
        self._ensure_parser()
        
        result = ParseResult()
        
        try:
            source_bytes = source_code.encode('utf-8')
            tree = self._parser.parse(source_bytes)
            result.root_node = tree.root_node
            
            # Парсим дерево — используем существующий метод _parse_node
            self._parse_node(tree.root_node, source_bytes, result, parent_class=None)
            
            # Собираем синтаксические ошибки — используем существующий метод _collect_errors
            self._collect_errors(tree.root_node, source_bytes, result)
            
            result.success = len(result.errors) == 0
            
        except Exception as e:
            result.errors.append(f"Parse error: {str(e)}")
            result.success = False
        
        return result

    def get_defined_elements(self, source_code: str) -> set[str]:
        """
        Возвращает множество имен всех классов и методов/функций в коде.
        Формат имен: 'ClassName', 'ClassName.method_name', 'function_name'.
        """
        try:
            result = self.parse(source_code)
            elements = set()
            for cls in result.classes:
                elements.add(cls.name)
                for method in cls.methods:
                    elements.add(f"{cls.name}.{method.name}")
            for func in result.functions:
                elements.add(func.name)
            return elements
        except Exception as e:
            logger.warning(f"Error getting defined elements (Python): {e}")
            return set()
    
    
    def _collect_errors(self, node, source_bytes: bytes, result: ParseResult):
        """Рекурсивно собирает все ERROR узлы."""
        if node.type == "ERROR" or node.is_missing:
            line = node.start_point[0] + 1  # tree-sitter использует 0-indexed
            col = node.start_point[1]
            
            # Пытаемся получить контекст ошибки
            error_text = source_bytes[node.start_byte:node.end_byte].decode('utf-8', errors='replace')
            if len(error_text) > 50:
                error_text = error_text[:50] + "..."
            
            message = f"Syntax error: unexpected '{error_text}'" if error_text.strip() else "Syntax error"
            result.errors.append((line, col, message))
        
        for child in node.children:
            self._collect_errors(child, source_bytes, result)
    
    def _parse_node(
        self, 
        node, 
        source_bytes: bytes, 
        result: ParseResult,
        parent_class: Optional[str]
    ):
        """Рекурсивно парсит узлы дерева."""
        
        # Обработка импортов
        if node.type in ("import_statement", "import_from_statement"):
            import_text = source_bytes[node.start_byte:node.end_byte].decode('utf-8')
            result.imports.append(import_text)
            
            # Create structured import object
            parsed_import = ParsedImport(
                text=import_text,
                span=CodeSpan(
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    start_byte=node.start_byte,
                    end_byte=node.end_byte
                )
            )
            result.parsed_imports.append(parsed_import)
            return

        # Обработка decorated_definition (функция/класс с декораторами)
        if node.type == "decorated_definition":
            # Внутри есть definition (class или function)
            decorators = []
            decorator_spans = []
            definition_node = None
            
            for child in node.children:
                if child.type == "decorator":
                    dec_text = source_bytes[child.start_byte:child.end_byte].decode('utf-8')
                    decorators.append(dec_text.strip())
                    decorator_spans.append(CodeSpan(
                        start_line=child.start_point[0] + 1,
                        end_line=child.end_point[0] + 1,
                        start_byte=child.start_byte,
                        end_byte=child.end_byte,
                    ))
                elif child.type in ("class_definition", "function_definition"):
                    definition_node = child
            
            if definition_node:
                # Парсим definition, но используем span от decorated_definition
                self._parse_definition(
                    definition_node, 
                    source_bytes, 
                    result, 
                    parent_class,
                    decorators=decorators,
                    decorator_spans=decorator_spans,
                    outer_node=node  # Для правильного span
                )
            return
        
        # Обработка class_definition
        if node.type == "class_definition":
            self._parse_definition(node, source_bytes, result, parent_class)
            return
        
        # Обработка function_definition
        if node.type == "function_definition":
            self._parse_definition(node, source_bytes, result, parent_class)
            return
        
        # Рекурсия для остальных узлов
        for child in node.children:
            self._parse_node(child, source_bytes, result, parent_class)


    
    def _parse_definition(
        self,
        node,
        source_bytes: bytes,
        result: ParseResult,
        parent_class: Optional[str],
        decorators: List[str] = None,
        decorator_spans: List[CodeSpan] = None,
        outer_node = None
    ):
        """Парсит определение класса или функции."""
        decorators = decorators or []
        decorator_spans = decorator_spans or []
        
        # Используем outer_node для span если есть (для decorated definitions)
        span_node = outer_node or node
        
        span = CodeSpan(
            start_line=span_node.start_point[0] + 1,  # 1-indexed
            end_line=span_node.end_point[0] + 1,
            start_byte=span_node.start_byte,
            end_byte=span_node.end_byte,
        )
        
        # Отступ определения (колонка начала node, не outer_node)
        indent = node.start_point[1]
        
        # Получаем имя
        name = self._get_name(node, source_bytes)
        if not name:
            return
        
        # Проверяем есть ли ошибки внутри
        has_errors = self._has_errors_inside(node)
        
        # Находим body для определения body_start_line
        body = self._get_body(node)
        body_start_line = body.start_point[0] + 1 if body else span.start_line + 1
        
        if node.type == "class_definition":
            parsed_class = ParsedClass(
                name=name,
                span=span,
                decorators=decorators,
                decorator_spans=decorator_spans,
                has_errors=has_errors,
                body_start_line=body_start_line,
                indent=indent,
            )
            
            # Парсим методы внутри класса
            if body:
                for child in body.children:
                    self._parse_node(child, source_bytes, result, parent_class=name)
                
                # Собираем методы для этого класса
                parsed_class.methods = [
                    f for f in result.functions 
                    if f.parent_class == name
                ]
                # Убираем методы из top-level functions
                result.functions = [
                    f for f in result.functions 
                    if f.parent_class != name
                ]
            
            result.classes.append(parsed_class)
        
        else:  # function_definition
            is_async = self._is_async(node, source_bytes)
            
            parsed_func = ParsedFunction(
                name=name,
                span=span,
                is_async=is_async,
                decorators=decorators,
                decorator_spans=decorator_spans,
                parent_class=parent_class,
                has_errors=has_errors,
                body_start_line=body_start_line,
                indent=indent,
            )
            
            result.functions.append(parsed_func)

    
    def _get_name(self, node, source_bytes: bytes) -> Optional[str]:
        """Извлекает имя класса/функции."""
        for child in node.children:
            if child.type == "identifier":
                return source_bytes[child.start_byte:child.end_byte].decode('utf-8')
        return None
    
    def _get_body(self, node):
        """Находит тело класса/функции (block node)."""
        for child in node.children:
            if child.type == "block":
                return child
        return None
    
    def _is_async(self, node, source_bytes: bytes) -> bool:
        """Проверяет, является ли функция async."""
        # Проверяем предшествующий токен или ищем async в детях
        for child in node.children:
            if child.type == "async":
                return True
            text = source_bytes[child.start_byte:child.end_byte].decode('utf-8')
            if text == "async":
                return True
        return False
    
    def _has_errors_inside(self, node) -> bool:
        """Проверяет, есть ли ERROR узлы внутри."""
        if node.type == "ERROR" or node.is_missing:
            return True
        
        for child in node.children:
            if self._has_errors_inside(child):
                return True
        
        return False

    def parse_block_fragment(self, code: str) -> Optional[dict]:
        """Parses an arbitrary Python code fragment and returns a structural map for indentation computation."""
        try:
            self._ensure_parser()
            if not self._parser:
                return None

            source_bytes = code.encode('utf-8')
            tree = self._parser.parse(source_bytes)
            if not tree or not tree.root_node:
                return None

            root_node_type = "module"
            for child in tree.root_node.children:
                child_text = source_bytes[child.start_byte:child.end_byte].decode('utf-8', errors='ignore')
                if child.type != "comment" and child_text.strip() != "":
                    root_node_type = child.type
                    break

            compound_types = {
                "for_statement", "while_statement", "if_statement", "try_statement",
                "with_statement", "match_statement", "function_definition",
                "async_function_definition", "class_definition", "decorated_definition",
                "else_clause", "elif_clause", "except_clause", "finally_clause",
                "except_group"
            }
            is_compound = any(child.type in compound_types for child in tree.root_node.children)

            has_errors = self._has_errors_inside(tree.root_node)

            lines = code.splitlines()
            N = len(lines)
            line_depths = {}

            def walk(node, current_block_depth):
                if node.type == "ERROR":
                    return
                node_text = source_bytes[node.start_byte:node.end_byte].decode('utf-8', errors='ignore')
                is_meaningful = (node.type != "comment") and (node_text.strip() != "")
                if is_meaningful:
                    line = node.start_point[0]
                    line_depths.setdefault(line, []).append(current_block_depth)

                for child in node.children:
                    next_depth = current_block_depth + 1 if node.type == "block" else current_block_depth
                    walk(child, next_depth)

            walk(tree.root_node, 0)

            line_indent_map = {}
            for L in range(N):
                if L in line_depths and line_depths[L]:
                    line_indent_map[L] = min(line_depths[L]) * 4

            for L in range(N):
                if L not in line_indent_map:
                    next_val = 0
                    for next_L in range(L + 1, N):
                        if next_L in line_indent_map:
                            next_val = line_indent_map[next_L]
                            break
                    line_indent_map[L] = next_val

            return {
                "root_node_type": root_node_type,
                "is_compound": is_compound,
                "has_errors": has_errors,
                "line_indent_map": line_indent_map
            }
        except Exception as e:
            logger.debug(f"parse_block_fragment failed: {e}", exc_info=True)
            return None

    
    # ========================================================================
    # CONVENIENCE METHODS
    # ========================================================================
    
    def find_class(self, source_code: str, class_name: str) -> Optional[ParsedClass]:
        """Находит класс по имени."""
        result = self.parse(source_code)
        return result.get_class(class_name)
    
    def find_function(self, source_code: str, func_name: str) -> Optional[ParsedFunction]:
        """Находит top-level функцию по имени."""
        result = self.parse(source_code)
        return result.get_function(func_name)
        
    
    def find_method(
        self, 
        source_code: str, 
        class_name: str, 
        method_name: str
    ) -> Optional[ParsedFunction]:
        """Находит метод в классе."""
        result = self.parse(source_code)
        return result.get_method(class_name, method_name)
    
    def get_node_text(self, source_code: str, span: CodeSpan) -> str:
        """Извлекает текст по span."""
        lines = source_code.splitlines(keepends=True)
        
        # span.start_line и span.end_line — 1-indexed
        start_idx = span.start_line - 1
        end_idx = span.end_line  # exclusive для slice
        
        return ''.join(lines[start_idx:end_idx])


    def get_element_indent(self, source_code: str, element_name: str, parent_class: Optional[str] = None) -> int:
        """
        Определяет отступ элемента (класса, метода, функции) через Tree-sitter.
        
        Args:
            source_code: Исходный код
            element_name: Имя элемента (класс, метод, функция)
            parent_class: Имя родительского класса (для методов)
            
        Returns:
            Отступ в пробелах, или 0 если элемент не найден
        """
        result = self.parse(source_code)
        
        if parent_class:
            # Ищем метод в классе
            method = result.get_method(parent_class, element_name)
            if method:
                return method.indent
        else:
            # Ищем класс
            cls = result.get_class(element_name)
            if cls:
                return cls.indent
            
            # Ищем функцию
            func = result.get_function(element_name)
            if func:
                return func.indent
        
        return 0

    def find_element(self, source_code: str, language: str, name: str, element_type: str = "all") -> Optional[Dict[str, Any]]:
        """
        Generic element finder for Python (implements same interface as MultiLanguageParser).
        """
        if language != "python":
            return None
            
        result = self.parse(source_code)
        
        target = None
        if element_type == "class":
            target = result.get_class(name)
        elif element_type in ("function", "method"):
            # Check for functions first
            target = result.get_function(name)
            if not target:
                # Check all classes for the method
                for cls in result.classes:
                    target = result.get_method(cls.name, name)
                    if target: break
        else: # "all"
            target = result.get_class(name) or result.get_function(name)
            if not target:
                for cls in result.classes:
                    target = result.get_method(cls.name, name)
                    if target: break
                    
        if target:
            content = self.get_node_text(source_code, target.span)
            return {
                "name": target.name,
                "type": "class" if isinstance(target, ParsedClass) else "function",
                "content": content,
                "start_line": target.span.start_line,
                "end_line": target.span.end_line
            }
        return None

    def get_used_identifiers(self, source_code: str, language: str) -> set[str]:
        """Extract identifiers from Python code using tree-sitter."""
        try:
            ts_parser, _ = _get_parser()
            tree = ts_parser.parse(source_code.encode('utf-8'))
            identifiers = set()
            
            # Simple walk to collect all identifiers
            def walk(node):
                if node.type in ("identifier", "attribute"):
                    name = source_code.encode('utf-8')[node.start_byte:node.end_byte].decode('utf-8', errors='ignore')
                    if name: identifiers.add(name)
                for child in node.children: walk(child)
            
            walk(tree.root_node)
            return identifiers
        except Exception as e:
            logger.warning(f"Error extracting Python identifiers: {e}")
            return set()

    def get_defined_elements(self, source_code: str, language: str) -> set[str]:
        """Get names of all classes and functions defined in Python code."""
        result = self.parse(source_code)
        names = set()
        for cls in result.classes:
            names.add(cls.name)
            for m in cls.methods: names.add(m.name)
        for f in result.functions:
            names.add(f.name)
        return names

# ============================================================================
# MODULE-LEVEL INSTANCE
# ============================================================================

# Глобальный экземпляр для удобства
_default_parser: Optional[FaultTolerantParser] = None


def get_parser() -> FaultTolerantParser:
    """Возвращает глобальный экземпляр парсера."""
    global _default_parser
    if _default_parser is None:
        _default_parser = FaultTolerantParser()
    return _default_parser


_ml_parser: Optional[MultiLanguageParser] = None

def get_multi_language_parser() -> MultiLanguageParser:
    """Returns singleton instance of MultiLanguageParser."""
    global _ml_parser
    if _ml_parser is None:
        _ml_parser = MultiLanguageParser()
    return _ml_parser


class MultiLanguageParser:
    """Multi-language fault-tolerant parser based on Tree-sitter. Supports JavaScript, TypeScript, Go, and Java. Each language has its own parser instance with lazy initialization."""

    LANGUAGE_CONFIGS: Dict[str, Dict] = {
        'javascript': {
            'module': 'tree_sitter_javascript',
            'extensions': ['.js', '.jsx', '.mjs', '.cjs'],
            'function_types': ['function_declaration', 'generator_function_declaration', 'method_definition', 'function_expression', 'arrow_function',],
            'class_types': ['class_declaration'],
            'body_type': 'statement_block',
        },
        'typescript': {
            'module': 'tree_sitter_typescript',
            'attr': 'language_typescript',
            'extensions': ['.ts', '.tsx', '.cts', '.mts'],
            'function_types': ['function_declaration', 'generator_function_declaration', 'method_definition', 'function_expression', 'arrow_function',],
            'class_types': ['class_declaration', 'interface_declaration', 'type_alias_declaration', 'enum_declaration'],
            'body_type': 'statement_block',
        },
        'go': {
            'module': 'tree_sitter_go',
            'extensions': ['.go'],
            'function_types': ['function_declaration', 'method_declaration'],
            'class_types': ['type_declaration'],
            'body_type': 'block',
        },
        'java': {
            'module': 'tree_sitter_java',
            'extensions': ['.java'],
            'function_types': ['method_declaration', 'constructor_declaration'],
            'class_types': ['class_declaration', 'interface_declaration', 'enum_declaration', 'record_declaration'],
            'body_type': 'block',
        },
    }
    
    def __init__(self):
            """Initialize parser cache."""
            self._parsers: Dict[str, any] = {}
            self._languages: Dict[str, any] = {}
            
            if 'tsx' not in MultiLanguageParser.LANGUAGE_CONFIGS:
                MultiLanguageParser.LANGUAGE_CONFIGS['tsx'] = {
                    'module': 'tree_sitter_typescript',
                    'attr': 'language_tsx',
                    'extensions': ['.tsx'],
                    'function_types': ['function_declaration', 'generator_function_declaration', 'method_definition'],
                    'class_types': ['class_declaration', 'interface_declaration', 'type_alias_declaration', 'enum_declaration'],
                    'body_type': 'statement_block',
                }                
                
                # Remove '.tsx' from typescript extensions
                ts_config = MultiLanguageParser.LANGUAGE_CONFIGS['typescript']
                if '.tsx' in ts_config.get('extensions', []):
                    ts_config['extensions'].remove('.tsx')


            # === ДОБАВЛЕНО: Регистрация JSX для парсинга React файлов ===
            # Стандартный парсер JavaScript не понимает JSX-теги (<div> и т.д.).
            # Используем language_tsx, так как она является надмножеством и отлично парсит .jsx
            if 'jsx' not in MultiLanguageParser.LANGUAGE_CONFIGS:
                MultiLanguageParser.LANGUAGE_CONFIGS['jsx'] = {
                    'module': 'tree_sitter_typescript',
                    'attr': 'language_tsx',
                    'extensions': ['.jsx'],
                    'function_types': ['function_declaration', 'generator_function_declaration', 'method_definition'],
                    'class_types': ['class_declaration'],
                    'body_type': 'statement_block',
                }                
                
                # Убираем .jsx из javascript, чтобы не было конфликта
                js_config = MultiLanguageParser.LANGUAGE_CONFIGS.get('javascript', {})
                if '.jsx' in js_config.get('extensions', []):
                    js_config['extensions'].remove('.jsx')

    def _get_parser_for_language(self, language: str) -> tuple:
            """Get or create parser for specified language.

            Returns:
                tuple: (parser, language_object)

            Raises:
                ValueError: If language is not supported.
            """
            if language in self._parsers:
                return (self._parsers[language], self._languages[language])

            if language not in self.LANGUAGE_CONFIGS:
                raise ValueError(f"Unsupported language: {language}")
            config = self.LANGUAGE_CONFIGS[language]

            try:
                # Import tree_sitter Parser class
                from tree_sitter import Language, Parser

                # Import the tree-sitter language module
                module_name = config['module']
                module = __import__(module_name)

                # Get the language object
                if 'attr' in config:
                    # For TypeScript, need to access specific attribute
                    lang_func = getattr(module, config['attr'])
                    lang_data = lang_func()
                else:
                    # For others, use default language attribute
                    lang_data = module.language()

                if isinstance(lang_data, Language):
                    lang_obj = lang_data
                else:
                    lang_obj = Language(lang_data)

                # Create parser
                parser = Parser(lang_obj)

                # Cache for future use
                self._parsers[language] = parser
                self._languages[language] = lang_obj

                return (parser, lang_obj)

            except ImportError as e:
                raise ValueError(f"Tree-sitter language module not installed for {language}: {e}")
            except Exception as e:
                raise ValueError(f"Failed to initialize parser for {language}: {e}")



    def get_language_for_file(self, file_path: str) -> Optional[str]:
            """Detect language from file extension"""
            ext = Path(file_path).suffix.lower()

            if ext == '.tsx':
                return 'tsx'

            for language, config in self.LANGUAGE_CONFIGS.items():
                if ext in config.get("extensions", []):
                    return language

            return None

    def is_supported(self, file_path: str) -> bool:
        """Check if file type is supported for parsing"""
        return self.get_language_for_file(file_path) is not None

    def chunk_file(self, file_path: str, language: str) -> List[MultiLanguageChunk]:
        """Parse file on disk and extract chunks (classes, functions, etc.).

        Reads bytes from disk, returns [] on OSError/FileNotFoundError/
        PermissionError. All parsing is delegated to ``chunk_source``.
        """
        try:
            with open(file_path, 'rb') as f:
                source_bytes = f.read()
        except (FileNotFoundError, PermissionError, OSError) as e:
            logger.warning(f"Cannot read {file_path}: {e}")
            return []

        try:
            source_code = source_bytes.decode('utf-8', errors='ignore')
        except Exception as e:
            logger.warning(f"Cannot decode {file_path}: {e}")
            return []

        return self.chunk_source(source_code, language, file_path)

    def chunk_source(self, source_code: str, language: str, file_path: str) -> List[MultiLanguageChunk]:
        """Parse a UTF-8 source string and return chunks (no filesystem I/O).

        Never raises: on unsupported language or any parse failure a file-level
        chunk is returned. ``file_path`` is used solely as chunk metadata and may
        be a VFS-relative path.
        """
        try:
            source_bytes = source_code.encode('utf-8')
        except Exception:
            source_bytes = b""

        try:
            parser, _lang_obj = self._get_parser_for_language(language)
        except Exception as e:
            logger.warning(f"No parser for {language}: {e}")
            return [self._create_file_level_chunk(file_path, source_bytes, language)]

        try:
            tree = parser.parse(source_bytes)
        except Exception as e:
            logger.warning(f"Parse error in {file_path}: {e}")
            return [self._create_file_level_chunk(file_path, source_bytes, language)]

        try:
            chunks = self._extract_chunks_from_tree(tree, source_bytes, file_path, language)
        except Exception as e:
            logger.warning(f"Chunk extraction failed in {file_path}: {e}")
            chunks = []

        if not chunks:
            return [self._create_file_level_chunk(file_path, source_bytes, language)]

        try:
            from app.utils.token_counter import TokenCounter
            _tc = TokenCounter()
        except Exception:
            _tc = None

        for chunk in chunks:
            try:
                if _tc is not None:
                    chunk.tokens = _tc.count(chunk.content)
                else:
                    chunk.tokens = len(chunk.content.split())
            except Exception:
                try:
                    chunk.tokens = len(chunk.content.split())
                except Exception:
                    chunk.tokens = 0

        return chunks

    def _extract_java_signature(self, node, source_bytes: bytes) -> str:
        """Build a normalized parameter-type signature for Java overloads."""
        params: List[str] = []
        try:
            for child in node.children:
                if child.type == 'formal_parameters':
                    for param in child.children:
                        if param.type in ('formal_parameter', 'spread_parameter', 'receiver_parameter'):
                            type_node = None
                            try:
                                type_node = param.child_by_field_name('type')
                            except Exception:
                                type_node = None
                            if type_node is None:
                                for pc in param.children:
                                    if 'type' in pc.type:
                                        type_node = pc
                                        break
                            if type_node is not None:
                                params.append(source_bytes[type_node.start_byte:type_node.end_byte].decode('utf-8', errors='ignore'))
                            else:
                                params.append(source_bytes[param.start_byte:param.end_byte].decode('utf-8', errors='ignore'))
        except Exception:
            return ""
        return '(' + ','.join(params) + ')'

    def _extract_chunks_from_tree(self, tree, source_bytes: bytes, file_path: str, language: str) -> List[MultiLanguageChunk]:
        """Walk tree and extract chunks matching language config"""
        config = self.LANGUAGE_CONFIGS.get(language, {})
        chunks = []
        
        # Extract imports block
        imports_content = self._extract_imports_block(tree, source_bytes, config)
        if imports_content:
            chunks.append(MultiLanguageChunk(
                file_path=file_path,
                kind="imports",
                name="imports",
                parent=None,
                start_line=1,
                end_line=1,
                tokens=len(imports_content.split()),
                content=imports_content,
                language=language
            ))
        
        # Walk tree and extract nodes
        self._walk_tree(
            tree.root_node,
            source_bytes,
            file_path,
            language,
            config,
            chunks,
            parent_name=None
        )
        
        return chunks

    def _walk_tree(self, node, source_bytes: bytes, file_path: str, language: str, config: Dict, chunks: List[MultiLanguageChunk], parent_name: Optional[str] = None):
        """Recursively walk tree and extract chunks (preserving successful paths).

        Extended for JS/TS export/arrow unwrapping, TS interface/type/enum,
        Go multi type_spec emission, Java constructor + overload signatures.
        """
        class_types = config.get("class_types", [])
        function_types = config.get("function_types", [])
        js_langs = ('javascript', 'typescript', 'tsx', 'jsx')

        # JS/TS: unwrap export_statement / export_default_declaration
        if language in js_langs and node.type in ('export_statement', 'export_default_declaration'):
            found_extracted = False
            for child in node.children:
                if child.type in class_types or child.type in function_types:
                    self._walk_tree(child, source_bytes, file_path, language, config, chunks, parent_name=parent_name)
                    found_extracted = True
                elif child.type in ('lexical_declaration', 'variable_declaration'):
                    self._walk_tree(child, source_bytes, file_path, language, config, chunks, parent_name=parent_name)
                    found_extracted = True
            if found_extracted:
                return
            for child in node.children:
                self._walk_tree(child, source_bytes, file_path, language, config, chunks, parent_name=parent_name)
            return

        # JS/TS: lexical_declaration / variable_declaration containing arrow/function
        if language in js_langs and node.type in ('lexical_declaration', 'variable_declaration'):
            emitted = False
            for vd in node.children:
                if vd.type != 'variable_declarator':
                    continue
                name_node = None
                value_node = None
                try:
                    name_node = vd.child_by_field_name('name')
                    value_node = vd.child_by_field_name('value')
                except Exception:
                    name_node = None
                if name_node is None or value_node is None:
                    continue
                is_func = False
                if value_node.type in ('function_expression', 'arrow_function'):
                    is_func = True
                elif value_node.type == 'call_expression':
                    def _contains_func(n):
                        if n.type in ('function_expression', 'arrow_function'):
                            return True
                        for c in n.children:
                            if _contains_func(c):
                                return True
                        return False
                    if _contains_func(value_node):
                        is_func = True
                if not is_func:
                    continue
                name = source_bytes[name_node.start_byte:name_node.end_byte].decode('utf-8', errors='ignore')
                if not name:
                    continue
                content = self._get_node_content(vd, source_bytes)
                kind = "method" if parent_name else "function"
                chunks.append(MultiLanguageChunk(
                    file_path=file_path,
                    kind=kind,
                    name=name,
                    parent=parent_name,
                    start_line=vd.start_point[0] + 1,
                    end_line=vd.end_point[0] + 1,
                    tokens=len(content.split()),
                    content=content,
                    language=language,
                ))
                emitted = True
            if emitted:
                return

        if node.type in class_types:
            name = self._extract_node_name(node, source_bytes, language)
            if name:
                content = self._get_node_content(node, source_bytes)
                chunks.append(MultiLanguageChunk(
                    file_path=file_path,
                    kind="class",
                    name=name,
                    parent=parent_name,
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    tokens=len(content.split()),
                    content=content,
                    language=language
                ))
                # Recursively process children with this class as parent
                for child in node.children:
                    self._walk_tree(child, source_bytes, file_path, language, config, chunks, parent_name=name)
                return

        elif node.type in function_types:
            name = self._extract_node_name(node, source_bytes, language)
            if name:
                content = self._get_node_content(node, source_bytes)
                kind = "method" if parent_name else "function"

                # [Go Specific] Strictly isolated override for Go method receivers
                if language == 'go' and node.type == 'method_declaration':
                    receiver_type = self._get_go_receiver_type(node, source_bytes)
                    if receiver_type:
                        parent_name = receiver_type
                        kind = "method"

                signature = ""
                if language == 'java' and node.type in ('method_declaration', 'constructor_declaration'):
                    signature = self._extract_java_signature(node, source_bytes)

                chunks.append(MultiLanguageChunk(
                    file_path=file_path,
                    kind=kind,
                    name=name,
                    parent=parent_name,
                    start_line=node.start_point[0] + 1,
                    end_line=node.end_point[0] + 1,
                    tokens=len(content.split()),
                    content=content,
                    language=language,
                    signature=signature
                ))
                return

        # Go: type_declaration with multiple type_spec children — emit one chunk per spec.
        if language == 'go' and node.type == 'type_declaration':
            try:
                type_specs = [c for c in node.children if c.type == 'type_spec']
            except Exception:
                type_specs = []
            if len(type_specs) > 1:
                for spec in type_specs:
                    spec_name = self._extract_node_name(spec, source_bytes, language)
                    if spec_name:
                        spec_content = self._get_node_content(spec, source_bytes)
                        chunks.append(MultiLanguageChunk(
                            file_path=file_path,
                            kind="class",
                            name=spec_name,
                            parent=parent_name,
                            start_line=spec.start_point[0] + 1,
                            end_line=spec.end_point[0] + 1,
                            tokens=len(spec_content.split()),
                            content=spec_content,
                            language=language,
                        ))
                return

        # Recursively process children
        for child in node.children:
            self._walk_tree(child, source_bytes, file_path, language, config, chunks, parent_name=parent_name)

    def _get_go_receiver_type(self, node, source_bytes: bytes) -> Optional[str]:
        """
        Extract receiver type name from Go method_declaration node.
        Handles both (s Type) and (s *Type).
        """
        if node.type != 'method_declaration':
            return None
            
        # Find the receiver parameter_list (the first one)
        receiver_list = None
        for child in node.children:
            if child.type == 'parameter_list':
                receiver_list = child
                break
        
        if not receiver_list:
            return None
            
        # Inside receiver_list, find the parameter_declaration
        for child in receiver_list.children:
            if child.type == 'parameter_declaration':
                # Find type_identifier or pointer_type -> type_identifier
                # Traverse children of parameter_declaration to find the type
                def find_type_id(n):
                    if n.type == 'type_identifier':
                        return source_bytes[n.start_byte:n.end_byte].decode('utf-8', errors='ignore')
                    for c in n.children:
                        res = find_type_id(c)
                        if res: return res
                    return None
                
                return find_type_id(child)
        return None

    def _extract_imports_block(self, tree, source_bytes: bytes, config: Dict) -> Optional[str]:
        """Extract imports block from tree"""
        import_types = ["import_statement", "import_declaration"]
        
        imports = []
        for node in tree.root_node.children:
            if node.type in import_types:
                imports.append(self._get_node_content(node, source_bytes))
        
        if imports:
            return "\n".join(imports)
        return None

    def _extract_node_name(self, node, source_bytes: bytes, language: Optional[str] = None) -> Optional[str]:
        """
        Extract identifier name from node with language-aware logic.

        Handles language-specific node structures:
        - Java method_declaration: method name is the last identifier before parameter_list
        - Go method_declaration: method name is the identifier not inside parameter_list
        - Go type_declaration / type_spec: name is inside first identifier
        - JS/TS interface/type_alias/enum: declared name identifier
        - constructor_declaration: name via parent class or identifier fallback
        - variable_declarator: name field
        - Other languages: first identifier child (default behavior)

        Returns None when no name is resolvable; never raises.
        """
        try:
            node_type = getattr(node, 'type', '')

            # variable_declarator: use the "name" field.
            if node_type == 'variable_declarator':
                try:
                    name_node = node.child_by_field_name('name')
                except Exception:
                    name_node = None
                if name_node is not None:
                    return source_bytes[name_node.start_byte:name_node.end_byte].decode('utf-8', errors='ignore')
                for child in node.children:
                    if child.type in ('identifier', 'property_identifier'):
                        return source_bytes[child.start_byte:child.end_byte].decode('utf-8', errors='ignore')
                return None

            # TS interface/type_alias/enum — declared name identifier
            if node_type in ('interface_declaration', 'type_alias_declaration', 'enum_declaration'):
                try:
                    name_node = node.child_by_field_name('name')
                except Exception:
                    name_node = None
                if name_node is not None:
                    return source_bytes[name_node.start_byte:name_node.end_byte].decode('utf-8', errors='ignore')
                for child in node.children:
                    if child.type in ('identifier', 'type_identifier', 'property_identifier'):
                        return source_bytes[child.start_byte:child.end_byte].decode('utf-8', errors='ignore')
                return None

            # constructor_declaration: name field or identifier; fallback to enclosing class
            if node_type == 'constructor_declaration':
                try:
                    name_node = node.child_by_field_name('name')
                except Exception:
                    name_node = None
                if name_node is not None:
                    return source_bytes[name_node.start_byte:name_node.end_byte].decode('utf-8', errors='ignore')
                for child in node.children:
                    if child.type in ('identifier', 'type_identifier'):
                        return source_bytes[child.start_byte:child.end_byte].decode('utf-8', errors='ignore')
                parent = getattr(node, 'parent', None)
                while parent is not None:
                    if getattr(parent, 'type', '') in ('class_declaration', 'record_declaration', 'enum_declaration'):
                        try:
                            pn = parent.child_by_field_name('name')
                        except Exception:
                            pn = None
                        if pn is not None:
                            return source_bytes[pn.start_byte:pn.end_byte].decode('utf-8', errors='ignore')
                        for c in parent.children:
                            if c.type in ('identifier', 'type_identifier'):
                                return source_bytes[c.start_byte:c.end_byte].decode('utf-8', errors='ignore')
                        break
                    parent = getattr(parent, 'parent', None)
                return None

            # Default behavior: return first identifier/property_identifier/type_identifier child
            if node_type != 'method_declaration' and node_type != 'type_declaration' and node_type != 'type_spec':
                for child in node.children:
                    if child.type in ("identifier", "property_identifier", "type_identifier"):
                        return source_bytes[child.start_byte:child.end_byte].decode('utf-8', errors='ignore')
                return None

            # Special handling for method_declaration (Java and Go)
            if node_type == 'method_declaration':
                # Go-specific: method name is field_identifier
                if language == 'go':
                    for child in node.children:
                        if child.type == 'field_identifier':
                            return source_bytes[child.start_byte:child.end_byte].decode('utf-8', errors='ignore')
                    # Fall through to general logic

                identifiers = []
                for child in node.children:
                    if child.type in ('identifier', 'field_identifier', 'type_identifier'):
                        identifiers.append(child)
                if identifiers:
                    last_identifier = identifiers[-1]
                    return source_bytes[last_identifier.start_byte:last_identifier.end_byte].decode('utf-8', errors='ignore')
                return None

            # Special handling for type_declaration / type_spec (Go class equivalent)
            if node_type == 'type_declaration':
                for child in node.children:
                    if child.type == 'type_spec':
                        for spec_child in child.children:
                            if spec_child.type in ('identifier', 'type_identifier'):
                                return source_bytes[spec_child.start_byte:spec_child.end_byte].decode('utf-8', errors='ignore')
                return None

            if node_type == 'type_spec':
                for spec_child in node.children:
                    if spec_child.type in ('identifier', 'type_identifier'):
                        return source_bytes[spec_child.start_byte:spec_child.end_byte].decode('utf-8', errors='ignore')
                return None

            return None
        except Exception as e:
            logger.debug(f"_extract_node_name failed: {e}")
            return None

    def _get_node_content(self, node, source_bytes: bytes) -> str:
        """Get source code content of node"""
        try:
            return source_bytes[node.start_byte:node.end_byte].decode('utf-8', errors='ignore')
        except Exception:
            return ""

    def _create_file_level_chunk(self, file_path: str, source_bytes: bytes, language: str) -> MultiLanguageChunk:
        """Create a file-level chunk when parsing fails or no chunks extracted"""
        try:
            content = source_bytes.decode('utf-8', errors='ignore')
        except Exception:
            content = ""
        
        return MultiLanguageChunk(
            file_path=file_path,
            kind="file",
            name=Path(file_path).name,
            parent=None,
            start_line=1,
            end_line=len(content.splitlines()),
            tokens=len(content.split()),
            content=content,
            language=language
        )

    def find_element(
            self,
            source_code: str,
            language: str,
            element_name: str,
            element_type: str = 'function',
            parent_name: Optional[str] = None
        ) -> Optional[Dict[str, Any]]:
            """Find a code element (function, method, class) by name in source code. Returns dict with start_line, end_line, indent, content or None."""
            try:
                # Validate language
                if language not in self.LANGUAGE_CONFIGS:
                    raise ValueError(f"Unsupported language: {language}")
        
                # Get parser
                ts_parser, _ = self._get_parser_for_language(language)
                source_bytes = source_code.encode('utf-8')
                tree = ts_parser.parse(source_bytes)
        
                # Get config
                config = self.LANGUAGE_CONFIGS[language]
                function_types = config.get('function_types', [])
                class_types = config.get('class_types', [])
        
                # Determine target types
                if element_type in ('function', 'method'):
                    target_types = function_types
                elif element_type == 'class':
                    target_types = class_types
                elif element_type == 'all':
                    target_types = class_types + function_types
                else:
                    target_types = function_types
        
                # Helper to collect all matching nodes
                all_found = []

                def find_all(node, target_name, types, current_parent=None):
                    node_name = None
                    is_class = node.type in class_types
                    is_target_type = node.type in types

                    if is_class or is_target_type:
                        node_name = self._extract_node_name(node, source_bytes, language)

                    next_parent = node_name if is_class else current_parent

                    if is_target_type and node_name == target_name:
                        if parent_name is None or current_parent == parent_name:
                            all_found.append((node, is_class))

                    for child in node.children:
                        find_all(child, target_name, types, next_parent)

                # Find the element
                find_all(tree.root_node, element_name, target_types)

                if not all_found:
                    return None

                # Prefer a class-kind node when a bare name collides with a
                # constructor method of the same name.
                found_node = None
                if len(all_found) > 1:
                    class_matches = [n for (n, is_c) in all_found if is_c]
                    if class_matches:
                        found_node = class_matches[0]
                if found_node is None:
                    found_node = all_found[0][0]
        
                # Extract content
                content = source_bytes[found_node.start_byte:found_node.end_byte].decode('utf-8', errors='ignore')
        
                return {
                    'start_line': found_node.start_point[0] + 1,
                    'end_line': found_node.end_point[0] + 1,
                    'indent': found_node.start_point[1],
                    'content': content
                }
    
            except Exception as e:
                logger.warning(f"Error finding element: {e}")
                return None


    def find_target_node(
            self,
            source_bytes: bytes,
            language: str,
            target_name: str,
            target_type: str,  # 'class', 'function', 'method'
            parent_name: Optional[str] = None
        ) -> Optional[Dict[str, Any]]:
            """
            [NEW] Finds a specific code element by name and type in the AST.
            Handles language-specific unwrapping (e.g., JS exports) and context (e.g., Go receivers).
            Returns 'ambiguous_target_method' dict if multiple matches found without parent context.
            
            Returns:
                Dict with 'node', 'start_line', 'end_line', 'indent', or {'error': 'ambiguous_target_method'}, or None.
            """
            try:
                ts_parser, _ = self._get_parser_for_language(language)
                tree = ts_parser.parse(source_bytes)
                
                config = self.LANGUAGE_CONFIGS[language]
                class_types = config.get('class_types', [])
                function_types = config.get('function_types', [])
                
                if target_type == 'class':
                    target_types = class_types
                elif target_type in ('function', 'method'):
                    target_types = function_types
                elif target_type == 'all':
                    if parent_name:
                        # If parent context is provided, we are looking for a method/function inside a class.
                        # We must NOT match nested classes with the same name!
                        target_types = function_types
                    else:
                        # No parent context: search both classes and functions/interfaces.
                        target_types = class_types + function_types
                else:
                    return None
                                
                all_matches = []
                
                def unwrap_export(node):
                    """For JS/TS: if node is export_statement or export_default, return the inner declaration."""
                    if language in ('javascript', 'typescript', 'tsx', 'jsx') and node.type in ('export_statement', 'export_default_declaration'):
                        for child in node.children:
                            if child.type in class_types or child.type in function_types:
                                return child
                            # ИСПРАВЛЕНИЕ 3: Разворачиваем переменные (export const MyComp = ...)
                            if child.type in ('lexical_declaration', 'variable_declaration'):
                                return child
                    return node
                
                def contains_function(node):
                    """Рекурсивно проверяет, содержит ли узел function_expression или arrow_function."""
                    if node.type in ('function_expression', 'arrow_function'):
                        return True
                    for c in node.children:
                        if contains_function(c):
                            return True
                    return False

                def walk(node, current_parent=None):
                    real_node = unwrap_export(node)
                    # If we unwrapped an export, we process the inner node directly
                    if real_node != node:
                        walk(real_node, current_parent)
                        return
                        
                    is_class = real_node.type in class_types
                    is_target_type = real_node.type in target_types
                    
                    node_name = None
                    
                    # ИСПРАВЛЕНИЕ 2: Обработка lexical_declaration / variable_declaration
                    # Если переменной присваивается функция (() => {}, function() {}) или HOC (memo(...))
                    if real_node.type in ('lexical_declaration', 'variable_declaration'):
                        for vd in real_node.children:
                            if vd.type == 'variable_declarator':
                                name_node = vd.child_by_field_name('name')
                                value_node = vd.child_by_field_name('value')
                                if name_node and value_node:
                                    is_var_func = False
                                    # Случай 1: Обычная стрелка или function expression
                                    if value_node.type in ('function_expression', 'arrow_function'):
                                        is_var_func = True
                                    # Случай 2: Обернуто в вызов функции (HOC, например memo(function...))
                                    elif value_node.type == 'call_expression':
                                        if contains_function(value_node):
                                            is_var_func = True
                                    
                                    if is_var_func:
                                        node_name = source_bytes[name_node.start_byte:name_node.end_byte].decode('utf-8', errors='ignore')
                                        is_target_type = True  # Считаем целью, если имя совпадет

                    if is_class or is_target_type:
                        if not node_name:
                            node_name = self._extract_node_name(real_node, source_bytes, language)
                        
                    next_parent = node_name if is_class else current_parent
                    
                    if is_target_type and node_name == target_name:
                        # If parent context is specified, enforce it strictly
                        if parent_name:
                            if language == 'go' and real_node.type == 'method_declaration':
                                receiver_type = self._get_go_receiver_type(real_node, source_bytes)
                                if receiver_type == parent_name:
                                    all_matches.append(real_node)
                            elif current_parent == parent_name:
                                all_matches.append(real_node)
                        else:
                            # No parent context, collect all matches to check for ambiguity
                            all_matches.append(real_node)
                            
                    for child in real_node.children:
                        walk(child, next_parent)                
                walk(tree.root_node)
                
                if not all_matches:
                    return None
                if len(all_matches) == 1:
                    found_node = all_matches[0]
                    return {
                        'node': found_node,
                        'start_line': found_node.start_point[0] + 1,
                        'end_line': found_node.end_point[0] + 1,
                        'indent': found_node.start_point[1]
                    }
                
                # Multiple matches found without parent context -> ambiguous
                return {'error': 'ambiguous_target_method'}
                
            except Exception as e:
                logger.warning(f"Error in find_target_node: {e}")
                return None

    def validate_syntax(self, source_code: str, language: str) -> Tuple[bool, List[str]]:
            """Validate syntax of source code using tree-sitter. Returns (is_valid, list_of_errors)."""
            try:
                # Get parser
                parser_info = self._get_parser_for_language(language)
                ts_parser = parser_info[0]
                tree = ts_parser.parse(source_code.encode('utf-8'))
        
                errors = []
        
                # Walk tree to find ERROR nodes and missing tokens
                def walk_tree(node):
                    # Robust structural error detection: 
                    # 1. ERROR nodes (syntax garbage)
                    # 2. is_missing flag (structural holes)
                    is_err = (node.type == 'ERROR')
                    
                    # Safe check for is_missing (property vs method across versions)
                    missing_attr = getattr(node, 'is_missing', False)
                    is_miss = missing_attr() if callable(missing_attr) else bool(missing_attr)
                    
                    if is_err:
                        line_num = node.start_point[0] + 1
                        text_snippet = source_code[node.start_byte:node.end_byte][:30].strip()
                        errors.append(f"Line {line_num}: Syntax error near '{text_snippet}'")
                    elif is_miss:
                        # [V18.25] Mapping of common symbols to human readable names
                        mapping = {
                            '}': 'closing brace "}"',
                            '{': 'opening brace "{"',
                            ')': 'closing parenthesis ")"',
                            '(': 'opening parenthesis "("',
                            ']': 'closing bracket "]"',
                            '[': 'opening bracket "["',
                            ';': 'semicolon ";"',
                            ':': 'colon ":"',
                        }
                        line_num = node.start_point[0] + 1
                        token_name = str(node.type)
                        display_name = mapping.get(token_name, f"token '{token_name}'")
                        errors.append(f"Line {line_num}: Missing {display_name}")
            
                    for child in node.children:
                        walk_tree(child)
        
                walk_tree(tree.root_node)
        
                return (len(errors) == 0, errors)
    
            except ValueError:
                # Unsupported language
                return (True, [])
            except Exception as e:
                logger.error(f"Error validating syntax for {language}: {e}")
                return (False, [f"Critical validation error: {str(e)}"])

    def get_missing_nodes(self, source_code: str, language: str) -> List[str]:
        """
        [NEW] Returns a list of detailed descriptions for MISSING tokens in the tree.
        As specified in v7.5 plan.
        """
        _, errors = self.validate_syntax(source_code, language)
        # Filter for MISSING nodes specifically
        return [e for e in errors if "Missing" in e]

    def auto_fix_syntax(self, source_code: str, language: str) -> Tuple[str, bool]:
            """
            Fix syntax errors in source code using a language-specific strategy.

            Supports Java, JavaScript, TypeScript, TSX, and Go.
            For other languages, returns code unchanged.

            Args:
                source_code: The source code to fix.
                language: The language of the source code.

            Returns:
                Tuple[str, bool]: (fixed_code, was_fixed)
            """
            try:
                # Language-specific fixable token types
                fixable_tokens = {
                    'java': {';'},
                    'javascript': {';', ')', '}', ']'},
                    'typescript': {';', ')', '}', ']'},
                    'tsx': {';', ')', '}', ']'},
                    'go': {'{', '}', ')'},
                }

                if language.lower() not in fixable_tokens:
                    return (source_code, False)

                fixable = fixable_tokens[language.lower()]

                # Get parser for this language
                try:
                    parser_info = self._get_parser_for_language(language)
                    parser = parser_info[0]
                except ValueError:
                    logger.warning(f"No parser available for {language}")
                    return (source_code, False)

                source_bytes = source_code.encode('utf-8')
                tree = parser.parse(source_bytes)

                # Collect missing token placements
                missing_token_lines: Dict[int, str] = {}

                def collect_missing_nodes(node):
                    """Recursively find is_missing nodes and record what token is missing."""
                    missing_attr = getattr(node, 'is_missing', False)
                    is_miss = missing_attr() if callable(missing_attr) else bool(missing_attr)
                    if is_miss and node.type in fixable:
                        line_num = node.start_point[0] + 1
                        token_type = node.type
                        # For Go, we need to be careful about token placement
                        if token_type not in missing_token_lines or token_type == '{':
                            # Later '{' overrides earlier (closest to the declaration)
                            missing_token_lines[line_num] = token_type
                    for child in node.children:
                        collect_missing_nodes(child)

                collect_missing_nodes(tree.root_node)

                if not missing_token_lines:
                    return (source_code, False)

                # Sort by line number for stable insertion
                lines = source_code.split('\n')
                modified = False

                for line_num in sorted(missing_token_lines.keys()):
                    line_idx = line_num - 1
                    if line_idx < 0 or line_idx >= len(lines):
                        continue
                    line = lines[line_idx]
                    stripped = line.rstrip()
                    token_type = missing_token_lines[line_num]

                    # Safety checks
                    if not stripped:
                        continue
                    # Don't add token if line already ends with one of these
                    if stripped[-1] in ';{}],':
                        continue
                    # Skip comment lines
                    stripped_lstrip = stripped.lstrip()
                    if stripped_lstrip.startswith('//') or stripped_lstrip.startswith('/*') or stripped_lstrip.startswith('*'):
                        continue
                    if stripped_lstrip.startswith('#'):
                        continue

                    # Skip block keywords at start of line (language-specific)
                    if language.lower() in ('java', 'javascript', 'typescript', 'tsx'):
                        block_keywords = (
                            'if', 'else', 'for', 'while', 'do', 'try', 'catch', 'finally',
                            'switch', 'class', 'interface', 'enum', '@',
                            'public', 'private', 'protected', 'static', 'abstract',
                            'synchronized', 'native', 'function', 'const', 'let', 'var',
                            'import', 'export', 'from',
                        )
                        first_word = stripped_lstrip.split()[0] if stripped_lstrip.split() else ''
                        if first_word in block_keywords and '{' in stripped:
                            continue
                    elif language.lower() == 'go':
                        block_keywords = (
                            'if', 'else', 'for', 'switch', 'select', 'func', 'type', 'var', 'const',
                            'import', 'package', 'return',
                        )
                        first_word = stripped_lstrip.split()[0] if stripped_lstrip.split() else ''
                        if first_word in block_keywords and token_type == '{':
                            continue
                        if first_word in block_keywords and token_type == '}':
                            continue
                        if stripped in ('{', '}'):
                            continue

                    # Insert token
                    trailing_ws = line[len(stripped):]
                    if language.lower() == 'go':
                        if token_type == '{':
                            # Go requires { on the same line, at the end
                            lines[line_idx] = stripped + ' {'
                        elif token_type == '}':
                            # Insert on a new line with appropriate indentation (same as current line)
                            indent = line[:len(line) - len(line.lstrip())]
                            lines[line_idx] = stripped + trailing_ws
                            # Insert new line after, but we already iterate by line_idx, so we need to be careful.
                            # Instead, we'll insert a new line after the current line.
                            # We'll do the modification by inserting into list; but since we are iterating sorted lines,
                            # it's safe as we'll not encounter new lines again.
                            lines.insert(line_idx + 1, indent + '}')
                            modified = True
                            continue
                        elif token_type == ')':
                            lines[line_idx] = stripped + ')'
                    else:
                        lines[line_idx] = stripped + token_type + trailing_ws

                    modified = True

                if not modified:
                    return (source_code, False)

                fixed_code = '\n'.join(lines)
                return (fixed_code, True)

            except Exception as e:
                logger.warning(f"Failed to auto-fix syntax for {language}: {e}")
                return (source_code, False)

    def get_defined_elements(self, source_code: str, language: str) -> set[str]:
        """
        Extract all class and method/function names from source code.
        Format: 'ClassName', 'ClassName.method_name', 'function_name'.
        """
        try:
            # Get parser
            ts_parser, _ = self._get_parser_for_language(language)
            source_bytes = source_code.encode('utf-8')
            tree = ts_parser.parse(source_bytes)
            
            config = self.LANGUAGE_CONFIGS.get(language, {})
            class_types = config.get("class_types", [])
            function_types = config.get("function_types", [])
            
            elements = set()
            
            def walk(node, parent_name=None):
                node_name = None
                is_class = node.type in class_types
                is_func = node.type in function_types
                
                if is_class or is_func:
                    node_name = self._extract_node_name(node, source_bytes, language)
                    if node_name:
                        if is_class:
                            elements.add(node_name)
                        else:
                            # Avoid duplicates like 'ClassName.ClassName' for constructors if needed, 
                            # but for integrity check simple string is fine.
                            full_name = f"{parent_name}.{node_name}" if parent_name else node_name
                            elements.add(full_name)
                
                # Update parent name ONLY if we found a class
                next_parent = node_name if is_class else parent_name
                
                for child in node.children:
                    walk(child, next_parent)
            
            walk(tree.root_node)
            return elements
        except Exception as e:
            logger.warning(f"Error extracting elements for {language}: {e}")
            return set()

    def get_used_identifiers(self, source_code: str, language: str) -> set[str]:
        """
        Extract all identifier names used in the source code using tree-sitter.
        Useful for dependency analysis of specific functions/classes.
        """
        try:
            # Get parser
            ts_parser, _ = self._get_parser_for_language(language)
            source_bytes = source_code.encode('utf-8')
            tree = ts_parser.parse(source_bytes)
            
            identifiers = set()
            
            # Types that represent usage of an entity
            usage_types = {
                "identifier", "property_identifier", "type_identifier", 
                "field_identifier", "scoped_identifier", "member_expression"
            }
            
            def walk(node):
                if node.type in usage_types:
                    # For complex types like member_expression, we might want to drill down,
                    # but usually individual identifiers inside them are enough.
                    name = source_bytes[node.start_byte:node.end_byte].decode('utf-8', errors='ignore')
                    if name:
                        # Filter out very short or purely numeric identifiers if needed,
                        # but usually better to return all for the tool to decide.
                        identifiers.add(name)
                
                for child in node.children:
                    walk(child)
            
            walk(tree.root_node)
            return identifiers
        except Exception as e:
            logger.warning(f"Error extracting used identifiers for {language}: {e}")
            return set()
        


def parse(source_code: str) -> ParseResult:
    """Парсит код используя глобальный парсер."""
    return get_parser().parse(source_code)


def find_class(source_code: str, class_name: str) -> Optional[ParsedClass]:
    """Находит класс по имени."""
    return get_parser().find_class(source_code, class_name)


def find_method(
    source_code: str, 
    class_name: str, 
    method_name: str
) -> Optional[ParsedFunction]:
    """Находит метод в классе."""
    return get_parser().find_method(source_code, class_name, method_name)


def find_function(source_code: str, func_name: str) -> Optional[ParsedFunction]:
    """Находит функцию по имени."""
    return get_parser().find_function(source_code, func_name)


# ============================================================================
# FALLBACK: AST + TREE-SITTER HYBRID
# ============================================================================

# (This function is being DELETED - no replacement code needed)
# The function will be removed by the parser when it sees this marker
