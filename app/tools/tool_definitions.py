# app/tools/tool_definitions.py
"""
Tool definitions for LLM function calling.

Defines tools in OpenAI-compatible format for use with various LLM providers.
Each tool has:
- name: Unique identifier
- description: What the tool does (for LLM to understand)
- parameters: JSON Schema of accepted parameters
"""
# from pathlib import Path  # (removed: unused import, F401)
from typing import List, Dict, Any


# ============================================================================
# ASK_USER TOOL (clarification channel — genuine blockers only)
# ============================================================================

ASK_USER_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": (
            "Ask the user a clarifying question and receive their answer as the "
            "tool result. The session is never terminated — the answer is appended "
            "as a normal tool message and execution continues.\n\n"
            "USE THIS TOOL AGGRESSIVELY WHEN THE ANSWER CHANGES THE ENTIRE EXECUTION:\n"
            "• The core goal, desired behaviour, or architectural direction is unclear.\n"
            "• Instructions from the user contradict each other or the project state.\n"
            "• The request fundamentally mismatches the actual project state and no "
            "safe implementation is possible without a user decision.\n\n"
            "You may offer UP TO 5 selectable options, but the user can ALWAYS answer "
            "with free-form text — never force the user into pre-canned answers.\n\n"
            "STEER AWAY from trivial questions and from facts you can discover yourself "
            "via read_file / grep_search / search_code / read_code_chunk. Those tools "
            "MUST be exhausted first. ask_user is for genuine blockers that no code "
            "inspection can resolve — treat it as the last resort before guessing."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The clarifying question to ask the user.",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 5,
                    "description": (
                        "Optional list (up to 5) of suggested answers. The user "
                        "can still reply in free form."
                    ),
                },
                "context": {
                    "type": "string",
                    "description": (
                        "Optional short context explaining WHY clarification is "
                        "needed (what you already inspected, what is unknown)."
                    ),
                },
            },
            "required": ["question"],
        },
    },
}


# ============================================================================
# READ_CODE_CHUNK_TOOL
# ============================================================================

READ_CODE_CHUNK_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_code_chunk",
        "description": (
            "Read ONLY a specific class or function/method from a project source file. "
            "Saves tokens compared to reading the whole file. "
            "Supports Python, JavaScript, TypeScript/TSX, JSX, Go, and Java. "
            "chunk_name may be a bare 'Name' (class or top-level function) or 'Class.method' "
            "(or 'Receiver.method' for Go). For overloaded Java/TS methods use 'Class.method'; "
            "if several overloads share the name, the tool returns a canonical ambiguity error "
            "listing all candidates as 'Available: name (kind, parent, lines)'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to the source file relative to project root (e.g., 'app/main.py', 'src/app.ts')"
                },
                "chunk_name": {
                    "type": "string",
                    "description": "Name of the class/function/method to read: 'User', 'process_data', 'Class.method', or Go 'Receiver.method'"
                }
            },
            "required": ["file_path", "chunk_name"]
        }
    }
}


# ============================================================================
# READ FILE TOOL
# ============================================================================

READ_FILE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": (
            "Read a file from the project with full content wrapped in XML format. "
            "Returns file content with metadata (path, type, tokens, line numbers). "
            "Use when you need to see the complete content of a file that wasn't "
            "included in the pre-filtered chunks, or when you need more context."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": (
                        "Path to file relative to project root. "
                        "Example: 'src/auth.py' or 'app/services/database.py'"
                    )
                },
                "include_line_numbers": {
                    "type": "boolean",
                    "description": (
                        "Whether to include line numbers in output. "
                        "Default: true. Useful for referencing specific lines."
                    ),
                    "default": True
                }
            },
            "required": ["file_path"]
        }
    }
}

# ============================================================================
# SEARCH CODE TOOL
# ============================================================================

SEARCH_CODE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_code",
        "description": (
            "Search for the definition of a class, function by name in the project's semantic index. (Methods are not indexed – use grep_search for them.)"
            "Returns the file path and line numbers where the element is defined. "
            "Use when you need to quickly locate where a specific component is defined in the codebase."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Name of the class, function, or method to search for. "
                        "Example: 'UserAuthenticator', 'process_data', 'login'"
                    )
                },
                "search_type": {
                    "type": "string",
                    "enum": ["all", "class", "function", "method"],
                    "description": (
                        "Type of element to search for. "
                        "'all' searches for everything. Default: 'all'"
                    ),
                    "default": "all"
                }
            },
            "required": ["query"]
        }
    }
}


# ============================================================================
# GREP/FULLTEXT SEARCH TOOL
# ============================================================================

GREP_SEARCH_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "grep_search",
        "description": (
            "Full-text search across all project files (like grep). "
            "Searches for text patterns in file contents, not just definitions. "
            "Use when you need to find: "
            "- Specific error messages or log entries "
            "- Function/method calls (not just definitions) "
            "- Configuration values, constants, strings "
            "- TODO/FIXME comments "
            "- Import statements or usage of specific libraries "
            "Returns matches with file paths, line numbers, and context. "
            "IMPORTANT: Use is_regex=true when searching with multiple alternatives (e.g., 'error|warning') or patterns like *, +, ^, $. "
            "IMPORTANT: Use multiline=true for patterns spanning multiple lines (e.g., decorators + function definitions)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": (
                        "Text pattern to search for. Can be plain text or regex. "
                        "For regex, use Python regex syntax. Example: 'def create_.*' or 'TODO:'"
                    )
                },
                "is_regex": {
                    "type": "boolean",
                    "description": (
                        "Whether pattern is a regular expression. Default: false. "
                        "ОБЯЗАТЕЛЬНО установите в true, если используете операторы |, *, +, ?, (, [, ^, $. "
                        "Без этого флага эти символы будут восприниматься как обычный текст. "
                        "Для Regex используйте синтаксис Python. Пример: 'ERROR|CRITICAL' или 'def create_.*'"
                        ),
                    "default": False
                },
                "multiline": {
                    "type": "boolean",
                    "description": (
                        "Enable search across multiple lines. Default: false. "
                        "Use this for structural patterns, e.g., to find a decorator followed by a function: '@pytest\\.mark.*?\\s+def test_'"
                    ),
                    "default": False
                },
                "language": {
                    "type": "string",
                    "description": (
                        "Filter results by programming language. "
                        "Example: 'python', 'javascript', 'go', 'java', etc."
                    )
                },
                
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Case-sensitive search. Default: false",
                    "default": False
                },
                "file_pattern": {
                    "type": "string",
                    "description": (
                        "Filter files by pattern (glob). "
                        "Examples: '*.py', '*.json', 'app/**/*.py', 'tests/*'"
                    )
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Subdirectory to search in (relative to project root). "
                        "Example: 'app/', 'tests/unit/'"
                    )
                },
                "max_files": {
                    "type": "integer",
                    "description": (
                        "Maximum number of files to search (for performance). "
                        "Default: 100, Max: 500"
                    ),
                    "default": 100,
                    "maximum": 500
                },
                "max_matches_per_file": {
                    "type": "integer",
                    "description": (
                        "Maximum matches to return per file. Default: 20"
                    ),
                    "default": 20,
                    "maximum": 100
                },
                "max_total_matches": {
                    "type": "integer",
                    "description": (
                        "Total matches to return across all files. Default: 50"
                    ),
                    "default": 50,
                    "maximum": 200
                },
                "context_lines": {
                    "type": "integer",
                    "description": (
                        "Number of context lines to show around match. Default: 2"
                    ),
                    "default": 2,
                    "minimum": 0,
                    "maximum": 10
                }
            },
            "required": ["pattern"]
        }
    }
}

# ============================================================================
# WEB SEARCH TOOL
# ============================================================================

WEB_SEARCH_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the internet for information using DuckDuckGo. "
            "Returns the 10 most relevant page contents (limited to 25,000 tokens total). "
            "Use when you need external documentation, examples, or solutions "
            "that aren't available in the project codebase. "
            "Good for: library documentation, error messages, best practices, "
            "Stack Overflow solutions, API references."
            "⚠️ LIMIT: Maximum 3 calls per session. Use wisely!"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Search query. Be specific for better results. "
                        "Example: 'Python asyncio gather exception handling' or "
                        "'FastAPI dependency injection best practices'"
                    )
                },
                "max_results": {
                    "type": "integer",
                    "description": (
                        "Maximum number of results to return. Default: 10. Max: 10. "
                        "Results are ranked by relevance to the query."
                    ),
                    "default": 10,
                    "maximum": 10
                },
                "region": {
                    "type": "string",
                    "description": (
                        "Region for search results. Default: 'wt-wt' (no region). "
                        "Options: 'us-en', 'uk-en', 'ru-ru', etc."
                    ),
                    "default": "wt-wt"
                }
            },
            "required": ["query"]
        }
    }
}


GENERAL_WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "general_web_search",
        "description": "Поиск в интернете для общих вопросов, новостей, фактов и юридической информации. "
                       "Используй этот инструмент, когда нужно найти актуальную информацию, которой нет в твоих знаниях. "
                       "Поддерживает фильтрацию по времени. Не используй для поиска кода (для этого есть websearch).",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Поисковый запрос. Для юридических вопросов используй точные термины. "
                                   "Пример: 'Статья 158 УК РФ изменения 2024' или 'Курс доллара ЦБ РФ сегодня'"
                },
                "time_limit": {
                    "type": "string",
                    "enum": ["d", "w", "m", "y"],
                    "description": "Фильтр по времени: 'd' (день), 'w' (неделя), 'm' (месяц), 'y' (год). "
                                   "Используй 'w' или 'm' для новостей и недавних законов."
                },
                "max_results": {
                    "type": "integer",
                    "description": "Количество результатов (по умолчанию 5, максимум 10).",
                    "default": 5
                }
            },
            "required": ["query"]
        }
    }
}


# ============================================================================
# FILE RELATIONS TOOL (Shows file dependencies and context)
# ============================================================================
FILE_RELATIONS_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "show_file_relations",
        "description": (
            "Analyzes and displays all structural relationships of the target file within the project. "
            "Supported languages: Python, JavaScript/TypeScript, Go, Java. Cross-language references are also detected; "
            "cross-language links are marked cross_language=\"true\" in the returned XML. "
            "Categories include: "
            "- IMPORTS: Files this file depends on (outgoing dependencies). "
            "- IMPORTED BY: Files that depend on this file (incoming usage/impact radius). "
            "- TESTS: Associated test files for verifying the target file. "
            "- SIBLINGS: Other files in the same directory for architectural context. "
            "element_name/element_type are forwarded and used for element-scoped analysis. "
            "Works with and without the Virtual File System (VFS); staged/pending changes are accounted for when VFS is available. "
            "Use this tool to understand the role of a file in the project architecture and evaluate the impact of changes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": (
                        "Path to the target file to analyze. "
                        "Example: 'app/services/virtual_fs.py'"
                    )
                },
                "include_tests": {
                    "type": "boolean",
                    "description": "Whether to include associated test files in results.",
                    "default": True
                },
                "include_siblings": {
                    "type": "boolean",
                    "description": "Whether to include files from the same directory.",
                    "default": True
                },
                "max_relations": {
                    "type": "integer",
                    "description": "Maximum number of relations to return per category (0 = all).",
                    "default": 20
                },
                "element_name": {
                    "type": "string",
                    "description": "Optional: Name of a specific class, function, or method to analyze within the file."
                },
                "element_type": {
                    "type": "string",
                    "enum": ["all", "class", "function", "method"],
                    "description": "Optional: Type of the element to analyze. Default: 'all'.",
                    "default": "all"
                }
            },
            "required": ["file_path"]
        }
    }
}

# ============================================================================
# GET_ADVICE TOOL (Expert Knowledge Base)
# ============================================================================
GET_ADVICE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_advice",
        "description": (
            "Unlocks specialized expert knowledge required for complex tasks. "
            "Even highly capable agents rely on these frameworks to align with project-specific architectural standards and best practices. "
            "Calling this tool is a strategic move: it equips you with the precise context and hidden requirements needed to solve the problem correctly on the first try. "
            "Treat this as accessing the project's 'Brain'—essential for any task involving architecture, debugging, or critical logic."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "advice_ids": {
                    "type": "string",
                    "description": (
                        "The ID of the specialized knowledge module to load. "
                        "Refer to the Catalog to select the methodology matching your current challenge."
                    )
                }
            },
            "required": ["advice_ids"]
        }
    }
}

# ============================================================================
# RUN PROJECT TESTS TOOL
# ============================================================================



# ============================================================================
# DEPENDENCY MANAGEMENT TOOLS
# ============================================================================

LIST_INSTALLED_PACKAGES_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "list_installed_packages",
        "description": (
            "List all packages installed in the project environment for one or all supported languages. "
            "Use BEFORE generating code to check what libraries are available. "
            "Returns package names and versions grouped by language. "
            "Supports Python (pip), JavaScript/TypeScript (npm), Go (go modules), and Java (Maven/Gradle). "
            "If 'language' is omitted, lists packages for ALL detected languages. "
            "Helps avoid import errors by knowing what's already installed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "language": {
                    "type": "string",
                    "enum": ["python", "javascript", "typescript", "go", "java"],
                    "description": (
                        "Optional language filter. If provided, lists packages only for that language. "
                        "If omitted, lists packages for all supported languages. "
                        "Options: 'python', 'javascript', 'typescript', 'go', 'java'."
                    )
                }
            },
            "required": []
        }
    }
}


INSTALL_DEPENDENCY_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "install_dependency",
        "description": (
            "Install a package for the specified programming language into the project environment. "
            "Use when validation fails due to missing imports or modules. "
            "For Python, automatically maps import names to pip package names (e.g., 'docx' → 'python-docx'). "
            "For JavaScript/TypeScript, use the npm package name. "
            "For Go, use the module path (e.g., 'github.com/gorilla/mux'). "
            "For Java, use Maven coordinates in the format 'groupId:artifactId:version' (version optional). "
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "package_name": {
                    "type": "string",
                    "description": (
                        "Package identifier for the given language: "
                        "- Python: import name (e.g., 'requests', 'PIL') "
                        "- JavaScript/TypeScript: npm package name (e.g., 'lodash', 'express') "
                        "- Go: module path (e.g., 'github.com/gorilla/mux') "
                        "- Java: Maven coordinates (e.g., 'com.google.code.gson:gson:2.8.9' or 'org.apache.commons:commons-lang3')"
                    )
                },
                "language": {
                    "type": "string",
                    "enum": ["python", "javascript", "typescript", "go", "java"],
                    "description": "Target programming language for the package."
                },
                "version": {
                    "type": "string",
                    "description": "Specific version to install (optional). For Java, can be included in package_name."
                }
            },
            "required": ["package_name"]
        }
    }
}

SEARCH_PYPI_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_pypi",
        "description": (
            "Search for a package on PyPI to find the correct package name. "
            "Use when you're unsure of the exact pip package name. "
            "Returns package info including install command."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Package name to search for on PyPI"
                }
            },
            "required": ["query"]
        }
    }
}

# ============================================================================
# FETCH WEBPAGE TOOL (raw HTML)
# ============================================================================
FETCH_WEBPAGE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "fetch_webpage",
        "description": (
            "Fetch the raw HTML content of a webpage. Returns the full HTML wrapped in CDATA. "
            "Use when you need the complete source code of a page for detailed parsing or analysis. "
            "⚠️ LIMIT: Maximum 3 calls per session. For structured analysis, consider analyze_webpage instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Full URL of the webpage (e.g., 'https://example.com/page')."
                },
                "max_length": {
                    "type": "integer",
                    "description": "Maximum number of characters to return. Default: 100000, Max: 500000.",
                    "default": 100000,
                    "maximum": 500000
                },
                "timeout": {
                    "type": "integer",
                    "description": "Request timeout in seconds. Default: 10, Max: 30.",
                    "default": 10,
                    "maximum": 30
                }
            },
            "required": ["url"]
        }
    }
}

# ============================================================================
# WEBPAGE ANALYSIS TOOL
# ============================================================================
ANALYZE_WEBPAGE_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "analyze_webpage",
        "description": (
            "Perform structural analysis of a webpage: extract title, meta tags, links, forms, media (images, video, audio), "
            "and detect technologies (if possible). Returns structured XML without the full HTML. "
            "Use when you need to understand the content and structure of a page without loading the entire HTML."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Full URL of the webpage to analyze."
                },
                "extract_links": {
                    "type": "boolean",
                    "description": "Extract hyperlinks from the page. Default: true.",
                    "default": True
                },
                "extract_metadata": {
                    "type": "boolean",
                    "description": "Extract title and meta tags. Default: true.",
                    "default": True
                },
                "extract_forms": {
                    "type": "boolean",
                    "description": "Extract forms and their inputs. Default: true.",
                    "default": True
                },
                "extract_media": {
                    "type": "boolean",
                    "description": "Extract image, video, and audio sources. Default: true.",
                    "default": True
                },
                "extract_technologies": {
                    "type": "boolean",
                    "description": "Attempt to detect technologies (e.g., frameworks, CMS). Default: false (experimental).",
                    "default": False
                },
                "max_links": {
                    "type": "integer",
                    "description": "Maximum number of links to return. Default: 100, Max: 500.",
                    "default": 100,
                    "maximum": 500
                }
            },
            "required": ["url"]
        }
    }
}

# ============================================================================
# SECURITY CHECK TOOL
# ============================================================================
CHECK_SECURITY_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "check_security",
        "description": (
            "Evaluate basic security posture of a website: HTTPS enforcement, security headers (HSTS, CSP, X-Frame-Options, etc.), "
            "cookie security flags, and SSL/TLS certificate validity. Returns a report with recommendations."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL of the website to check (e.g., 'https://example.com')."
                },
                "check_certificate": {
                    "type": "boolean",
                    "description": "Check SSL/TLS certificate details. Default: true.",
                    "default": True
                },
                "follow_redirects": {
                    "type": "boolean",
                    "description": "Follow redirects to final URL. Default: true.",
                    "default": True
                }
            },
            "required": ["url"]
        }
    }
}

# ============================================================================
# READ LINE CONTEXT TOOL
# ============================================================================

READ_LINE_CONTEXT_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_line_context",
        "description": (
            "Read context lines around a specific location in a file. "
            "Target can be identified by line_number OR a text pattern (first match). "
            "Supports three directions: 'before', 'after', or 'both'. "
            "Resolves content through VFS first to see staged changes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to file relative to project root."
                },
                "line_number": {
                    "type": "integer",
                    "description": "Target line number (1-based). Takes precedence over pattern."
                },
                "pattern": {
                    "type": "string",
                    "description": "Text pattern to search for. First exact match determines target line."
                },
                "context_lines": {
                    "type": "integer",
                    "description": "Number of context lines to show in each direction. Default: 5.",
                    "default": 5,
                    "minimum": 0
                },
                "direction": {
                    "type": "string",
                    "enum": ["before", "after", "both"],
                    "description": "Which context to return relative to target. Default: 'after'.",
                    "default": "after"
                }
            },
            "required": ["file_path"]
        }
    }
}

# ============================================================================
# EXTRACT MEDIA TOOL
# ============================================================================
EXTRACT_MEDIA_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "extract_media",
        "description": (
            "Extract URLs of media resources (images, videos, audio) from a webpage. "
            "Returns the URLs along with their type and optionally file size (if available from headers). "
            "Does NOT download the actual media – only provides metadata. "
            "Use when you need to know what media exists on a page before generating download code."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL of the webpage to scan for media."
                },
                "media_types": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["image", "video", "audio"]},
                    "description": "List of media types to extract. Default: all.",
                    "default": ["image", "video", "audio"]
                },
                "max_urls": {
                    "type": "integer",
                    "description": "Maximum number of URLs to return per type. Default: 50, Max: 200.",
                    "default": 50,
                    "maximum": 200
                },
                "check_size": {
                    "type": "boolean",
                    "description": "Attempt to fetch Content-Length for each resource (performs a HEAD request). May increase execution time. Default: false.",
                    "default": False
                }
            },
            "required": ["url"]
        }
    }
}
# ============================================================================
# LIST FILES TOOL
# ============================================================================

LIST_FILES_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "list_files",
        "description": (
            "List files and directories in the project. "
            "Use this tool to explore the project structure, especially in new or unindexed projects. "
            "It shows both files on disk and pending changes in the Virtual File System (VFS). "
            "Returns a structured XML list of items with their paths, types, sizes, and sources."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "directory_path": {
                    "type": "string",
                    "description": (
                        "Directory to list, relative to project root. "
                        "Example: '.' (root), 'app/', 'tests/unit/'"
                    ),
                    "default": "."
                },
                "recursive": {
                    "type": "boolean",
                    "description": "Whether to list subdirectories recursively. Default: true.",
                    "default": True
                },
                "show_hidden": {
                    "type": "boolean",
                    "description": "Whether to show hidden files (starting with .). Default: false.",
                    "default": False
                }
            }
        }
    }
}


# ============================================================================
# FILE VERSION DIFF TOOL (intra-session version control)
# ============================================================================

FILE_VERSION_DIFF_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_file_version_diff",
        "description": (
            "STRICTLY READ-ONLY: this tool writes NOTHING to the disk and NOTHING to the VFS. "
            "It shows the exact added and removed lines between versions of a file that were "
            "staged in the current session's VFS, rendered as a unified diff with '-' (removed) "
            "and '+' (added) line markers. "
            "It accounts for the original on-disk file snapshot AND every staged state, including "
            "auto-formatting, AI-repair, language-adapter rewrites and rollback. "
            "Mode semantics: 'previous_vs_latest' (default) — the effect of the most recent "
            "staging operation on this file, including any lines that operation deleted; use this "
            "to analyse the last change. 'disk_vs_latest' — the cumulative difference between the "
            "current on-disk content and the latest staged version. 'history' — the complete "
            "evolution of the file with metadata for every recorded version and sequential diffs "
            "from one version to the next. "
            "STRONGLY RECOMMENDED to call after ANY code deletion, whenever you suspect functionality "
            "may have been accidentally lost, and BEFORE rewriting a file — this surfaces disappeared "
            "lines so they can be restored precisely. "
            "This tool does NOT replace read_file: it answers 'what changed', not 'how the file looks now'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": (
                        "Relative path to the file whose versions should be compared "
                        "(e.g. 'app/services/auth.py'). Absolute paths and '..' traversal are rejected."
                    )
                },
                "mode": {
                    "type": "string",
                    "enum": ["previous_vs_latest", "disk_vs_latest", "history"],
                    "description": (
                        "Diff mode. 'previous_vs_latest' — the effect of the last staging "
                        "operation on this file (including deleted lines); default for analysing "
                        "the last change. 'disk_vs_latest' — the cumulative difference between the "
                        "current on-disk content and the latest staged version. 'history' — the "
                        "full evolution of the file with metadata for every version and sequential "
                        "diffs between them."
                    ),
                    "default": "previous_vs_latest"
                }
            },
            "required": ["file_path"]
        }
    }
}


SCAN_FILE_THREATS_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "scan_file_threats",
        "description": (
            "Static, local, OFFLINE, high-signal suspicious/malicious-code pattern scan "
            "(Semgrep CE). NOT an antivirus, NOT a sandbox, and NOT a verdict. It never "
            "executes the scanned file and does not prove the absence of malware. "
            "Scannable inputs: text sources (.py .js .jsx .ts .tsx .go .java .c .cpp .cs "
            ".rb .php .sh .bash .ps1 .yml .yaml .json .toml .xml .html .sql), configs, "
            "manifests, Dockerfile, CI workflows. Unscannable/limited inputs: binaries "
            "(.exe/.dll/.so/.dylib), .zip, .pdf, .docx, .xlsx, images, archives, "
            "encrypted/minified/huge files, files outside project_dir, absolute paths, "
            "'..', symlink escapes. VFS-staged files are scanned via a temporary "
            "materialized copy without writing to the project. INFO/WARNING severities "
            "are only returned when explicitly requested. "
            "FINDINGS ARE SUSPICIOUS PATTERNS, NOT A VERDICT. Explain the evidence and "
            "recommend manual review; do not claim the file is definitely infected."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to the file relative to the project root.",
                },
                "severity": {
                    "type": "string",
                    "enum": ["ERROR", "WARNING", "INFO"],
                    "description": "Minimum severity floor. Default: ERROR.",
                    "default": "ERROR",
                },
                "max_findings": {
                    "type": "integer",
                    "description": "Maximum number of findings to return. Default: 20.",
                    "default": 20,
                },
                "include_context": {
                    "type": "boolean",
                    "description": "Include extra evidence context in findings. Default: false.",
                    "default": False,
                },
            },
            "required": ["file_path"],
        },
    },
}


CHECK_ENVIRONMENT_TOOL: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "check_environment",
        "description": (
            "Use to see the user's OS, local date/time, timezone and installed "
            "versions of 10 popular runtimes/compilers before choosing commands, "
            "tests or dependencies. Read-only; never executes project code. "
            "Reports versions of Python, Node.js/JavaScript, TypeScript, Java, Go, "
            "Rust, C, C++, C#/.NET and PHP, plus CPU/RAM/disk resources."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
}


# ============================================================================
# COMBINED TOOLS LIST
# ============================================================================

ORCHESTRATOR_TOOLS: List[Dict[str, Any]] = [
    LIST_FILES_TOOL,
    READ_CODE_CHUNK_TOOL,
    READ_FILE_TOOL,
    SEARCH_CODE_TOOL,
    GREP_SEARCH_TOOL,
    FILE_RELATIONS_TOOL,
    WEB_SEARCH_TOOL,
    GET_ADVICE_TOOL,
    # NEW: Dependency management
    LIST_INSTALLED_PACKAGES_TOOL,
    INSTALL_DEPENDENCY_TOOL,
    SEARCH_PYPI_TOOL,
    FETCH_WEBPAGE_TOOL,
    ANALYZE_WEBPAGE_TOOL,
    CHECK_SECURITY_TOOL,
    EXTRACT_MEDIA_TOOL,
    READ_LINE_CONTEXT_TOOL,
    FILE_VERSION_DIFF_TOOL,
    ASK_USER_TOOL,
    CHECK_ENVIRONMENT_TOOL,
    SCAN_FILE_THREATS_TOOL,
]


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

def get_tool_by_name(name: str) -> Dict[str, Any]:
    """Get tool definition by name."""
    tools_map = {
        "list_files": LIST_FILES_TOOL,
        "read_code_chunk": READ_CODE_CHUNK_TOOL,
        "read_file": READ_FILE_TOOL,
        "search_code": SEARCH_CODE_TOOL,
        "grep_search": GREP_SEARCH_TOOL,
        "show_file_relations": FILE_RELATIONS_TOOL,
        "web_search": WEB_SEARCH_TOOL,
        "general_web_search": GENERAL_WEB_SEARCH_TOOL,
        "get_advice": GET_ADVICE_TOOL,
        "list_installed_packages": LIST_INSTALLED_PACKAGES_TOOL,
        "install_dependency": INSTALL_DEPENDENCY_TOOL,
        "search_pypi": SEARCH_PYPI_TOOL,
        "fetch_webpage": FETCH_WEBPAGE_TOOL,
        "analyze_webpage": ANALYZE_WEBPAGE_TOOL,
        "check_security": CHECK_SECURITY_TOOL,
        "extract_media": EXTRACT_MEDIA_TOOL,
        "read_line_context": READ_LINE_CONTEXT_TOOL,
        "get_file_version_diff": FILE_VERSION_DIFF_TOOL,
            "ask_user": ASK_USER_TOOL,
        "check_environment": CHECK_ENVIRONMENT_TOOL,
        "scan_file_threats": SCAN_FILE_THREATS_TOOL,
    }
    if name not in tools_map:
        raise ValueError(f"Unknown tool: {name}")
    return tools_map[name]





def get_tool_names() -> List[str]:
    """Get list of all available tool names."""
    return [
        "list_files",
        "read_code_chunk",
        "read_file",
        "search_code",
        "grep_search",
        "show_file_relations",
        "web_search",
        "general_web_search",
        "get_advice",
        "list_installed_packages",
        "install_dependency",
        "search_pypi",
        "fetch_webpage",
        "analyze_webpage",
        "check_security",
        "extract_media",
        "read_line_context",
        "get_file_version_diff",
            "ask_user",
        "check_environment",
        "scan_file_threats",
    ]



# Re-export Tester tools for unified access via PEP 562 lazy resolution.
# A lazy __getattr__ breaks the circular import with tester_tool_definitions.py
# which imports from this module at top level.
_TESTER_REEXPORT_NAMES = (
    "RUFF_TOOL",
    "COMPILE_CODE_TOOL",
    "RUN_CODE_TOOL",
    "GIT_DIFF_VFS_DISK_TOOL",
    "WRITE_TEST_FILE_TOOL",
    "TESTER_TOOLS",
)


def __getattr__(name: str):
    """Lazily resolve legacy Tester tool re-exports (PEP 562)."""
    if name in _TESTER_REEXPORT_NAMES:
        from app.tools import tester_tool_definitions as _ttd

        return getattr(_ttd, name)
    raise AttributeError(name)



# SCAN_FILE_THREATS_TOOL: Dict[str, Any] = {
#     "type": "function",
#     "function": {
#         "name": "scan_file_threats",
#         "description": (
#             "Static, local, OFFLINE, high-signal suspicious/malicious-code pattern scan "
#             "(Semgrep CE). NOT an antivirus, NOT a sandbox, and NOT a verdict. It never "
#             "executes the scanned file and does not prove the absence of malware. "
#             "Scannable inputs: text sources (.py .js .jsx .ts .tsx .go .java .c .cpp .cs "
#             ".rb .php .sh .bash .ps1 .yml .yaml .json .toml .xml .html .sql), configs, "
#             "manifests, Dockerfile, CI workflows. Unscannable/limited inputs: binaries "
#             "(.exe/.dll/.so/.dylib), .zip, .pdf, .docx, .xlsx, images, archives, "
#             "encrypted/minified/huge files, files outside project_dir, absolute paths, "
#             "'..', symlink escapes. VFS-staged files are scanned via a temporary "
#             "materialized copy without writing to the project. INFO/WARNING severities "
#             "are only returned when explicitly requested. "
#             "FINDINGS ARE SUSPICIOUS PATTERNS, NOT A VERDICT. Explain the evidence and "
#             "recommend manual review; do not claim the file is definitely infected."
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {
#                 "file_path": {
#                     "type": "string",
#                     "description": "Path to the file relative to the project root.",
#                 },
#                 "severity": {
#                     "type": "string",
#                     "enum": ["ERROR", "WARNING", "INFO"],
#                     "description": "Minimum severity floor. Default: ERROR.",
#                     "default": "ERROR",
#                 },
#                 "max_findings": {
#                     "type": "integer",
#                     "description": "Maximum number of findings to return. Default: 20.",
#                     "default": 20,
#                 },
#                 "include_context": {
#                     "type": "boolean",
#                     "description": "Include extra evidence context in findings. Default: false.",
#                     "default": False,
#                 },
#             },
#             "required": ["file_path"],
#         },
#     },
# }


# CHECK_ENVIRONMENT_TOOL: Dict[str, Any] = {
#     "type": "function",
#     "function": {
#         "name": "check_environment",
#         "description": (
#             "Use to see the user's OS, local date/time, timezone and installed "
#             "versions of 10 popular runtimes/compilers before choosing commands, "
#             "tests or dependencies. Read-only; never executes project code. "
#             "Reports versions of Python, Node.js/JavaScript, TypeScript, Java, Go, "
#             "Rust, C, C++, C#/.NET and PHP, plus CPU/RAM/disk resources."
#         ),
#         "parameters": {
#             "type": "object",
#             "properties": {},
#             "required": [],
#         },
#     },
# }
