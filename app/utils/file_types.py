# app/utils/file_types.py
from pathlib import Path


class FileTypeDetector:
    """
    Определение типа файла по расширению.
    """

    CODE_EXTENSIONS = {
        ".py": "code/python",
        ".go": "code/go",
        ".js": "code/js",
        ".jsx": "code/js",
        ".mjs": "code/js",
        ".ts": "code/ts",
        ".tsx": "code/ts",
        ".java": "code/java",
    }

    TEXT_EXTENSIONS = {
        ".md": "text/md",
        ".markdown": "text/md",
        ".txt": "text/txt",
        ".rst": "text/rst",
    }

    DATA_EXTENSIONS = {
        ".csv": "data/csv",
        ".tsv": "data/csv",
        ".xlsx": "data/xlsx",
        ".xls": "data/xlsx",
        ".json": "data/json",
        ".jsonl": "data/jsonl",
    }

    SQL_EXTENSIONS = {
        ".sql": "sql",
    }

    CONFIG_EXTENSIONS = {
        ".yaml": "config/yaml",
        ".yml": "config/yaml",
        ".ini": "config/ini",
        ".toml": "config/toml",
        ".env": "config/env",
    }

    IMAGE_EXTENSIONS = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".svg": "image/svg+xml",
    }

    #: Raster image MIME types accepted by the OpenAI Vision ``image_url``
    #: content-part contract. SVG is an XML *text* format and must never be
    #: sent as an ``image_url`` data URL.
    OPENAI_VISION_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}

    def detect(self, path: str) -> str:
        p = Path(path)
        ext = p.suffix.lower()

        if ext in self.CODE_EXTENSIONS:
            return self.CODE_EXTENSIONS[ext]
        if ext in self.SQL_EXTENSIONS:
            return self.SQL_EXTENSIONS[ext]
        if ext in self.TEXT_EXTENSIONS:
            return self.TEXT_EXTENSIONS[ext]
        if ext in self.DATA_EXTENSIONS:
            return self.DATA_EXTENSIONS[ext]
        if ext in self.CONFIG_EXTENSIONS:
            return self.CONFIG_EXTENSIONS[ext]
        if ext in self.IMAGE_EXTENSIONS:
            return self.IMAGE_EXTENSIONS[ext]

        return "other"

    def is_image(self, file_type: str) -> bool:
        """True when ``file_type`` denotes an image (MIME ``image/*`` or legacy 'image')."""
        if not file_type:
            return False
        if file_type == "image":
            return True
        return file_type.startswith("image/")

    def is_openai_supported_image(self, file_type: str) -> bool:
        """True when ``file_type`` is a raster format accepted by OpenAI Vision."""
        if not file_type or not isinstance(file_type, str):
            return False
        if file_type == "image":
            return True
        return file_type in self.OPENAI_VISION_MIMES

    def is_chunkable_code(self, file_type: str) -> bool:
        """Можно ли применить AST/структурное чанкирование."""
        return file_type in ("code/python", "code/go", "code/js", "code/ts", "code/java", "sql")

    def is_text_based(self, file_type: str) -> bool:
        """Текстовый файл (можно читать как UTF-8)."""
        if file_type == "image/svg+xml":
            return True
        if self.is_image(file_type):
            return False
        return (
            file_type.startswith("code/") or
            file_type.startswith("text/") or
            file_type.startswith("data/") or
            file_type.startswith("config/") or
            file_type == "sql"
        )
