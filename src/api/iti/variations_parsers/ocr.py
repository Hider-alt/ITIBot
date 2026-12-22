import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from bs4 import BeautifulSoup

from src.api.iti.variations_parsers._parser_ import PDFParser
from src.models.variation import Variation
from src.utils.pdf_utils import save_pdf
from src.utils.utils import to_thread

_WORKER_SCRIPT = Path(__file__).with_name("ocr_worker.py")
_RESULT_PREFIX = "OCR_WORKER_RESULT:"
_TMP_DIR = Path("assets/tmp-ocr")
_WORKER_TIMEOUT_SECONDS = 180


class OCRParser(PDFParser):
    def __init__(self):
        super().__init__()
        self.__required_headers = {'Ora', 'Classe', 'Aula', 'Docente assente', 'Sostituto 1', 'Sostituto 2', 'Note'}
        self.__required_headers_lower = {header.lower() for header in self.__required_headers}

    async def _try_all_rotation_parsing(self, pdf: bytes) -> list[Variation] | None:
        return await self._parse(pdf)

    @to_thread
    def _parse(self, pdf: bytes) -> list[Variation] | None:
        _TMP_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=_TMP_DIR, suffix=".pdf", delete=False) as tmp_pdf:
            pdf_path = tmp_pdf.name

        try:
            save_pdf(pdf, pdf_path)
            tables_html = self._run_worker(pdf_path)
        finally:
            try:
                os.remove(pdf_path)
            except OSError:
                pass

        return self._parse_tables_html(tables_html)

    @staticmethod
    def _run_worker(pdf_path: str) -> list[str]:
        """
        Runs OCR in a short-lived subprocess so the OS reclaims all Paddle/oneDNN RAM when it exits.
        """
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env.setdefault("OMP_NUM_THREADS", "1")
        env.setdefault("MKL_NUM_THREADS", "1")
        env.setdefault("FLAGS_use_mkldnn", "0")
        env.setdefault("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT", "0")

        proc = subprocess.run(
            [sys.executable, str(_WORKER_SCRIPT), pdf_path],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=_WORKER_TIMEOUT_SECONDS,
        )

        if proc.returncode != 0:
            stderr_tail = (proc.stderr or "").strip()[-2000:]
            raise RuntimeError(f"OCR worker failed with exit code {proc.returncode}: {stderr_tail}")

        for line in reversed(proc.stdout.splitlines()):
            if line.startswith(_RESULT_PREFIX):
                data = json.loads(line[len(_RESULT_PREFIX):])
                return data.get("tables_html", [])

        stderr_tail = (proc.stderr or "").strip()[-1000:]
        raise RuntimeError(f"OCR worker did not emit a result payload. stderr: {stderr_tail}")

    def _parse_tables_html(self, tables_html: list[str]) -> list[Variation] | None:
        if not tables_html:
            return None

        variations: list[Variation] = []
        found_valid_header = False
        active_col_spans: dict[str, tuple[int, int]] | None = None
        active_width: int | None = None

        for html in tables_html:
            grid = self.__html_table_to_grid(html)
            if not grid:
                continue

            header_idx, col_spans = self.__find_header_row(grid)
            if header_idx is not None and col_spans is not None:
                found_valid_header = True
                active_col_spans = col_spans
                active_width = len(grid[header_idx])
                data_rows = grid[header_idx + 1:]
            elif active_col_spans is not None and active_width is not None and len(grid[0]) == active_width:
                data_rows = grid
            else:
                continue

            variations.extend(self.__parse_rows(data_rows, active_col_spans))

        if not found_valid_header:
            return None

        return variations

    @staticmethod
    def __html_table_to_grid(html: str) -> list[list[str]]:
        """
        Expands an HTML table (including colspan/rowspan) into a rectangular 2D list of strings.
        """
        soup = BeautifulSoup(html, "html.parser")
        tr_elements = soup.find_all("tr")
        if not tr_elements:
            return []

        rows: list[dict[int, str]] = []
        pending_rowspans: dict[tuple[int, int], str] = {}
        max_cols = 0

        for r_idx, tr in enumerate(tr_elements):
            row_map: dict[int, str] = {}
            c_idx = 0

            while (r_idx, c_idx) in pending_rowspans:
                row_map[c_idx] = pending_rowspans.pop((r_idx, c_idx))
                c_idx += 1

            for cell in tr.find_all(["td", "th"]):
                while c_idx in row_map or (r_idx, c_idx) in pending_rowspans:
                    if (r_idx, c_idx) in pending_rowspans:
                        row_map[c_idx] = pending_rowspans.pop((r_idx, c_idx))
                    c_idx += 1

                text = cell.get_text(" ", strip=True)
                try:
                    colspan = max(1, int(cell.get("colspan", 1)))
                except (TypeError, ValueError):
                    colspan = 1
                try:
                    rowspan = max(1, int(cell.get("rowspan", 1)))
                except (TypeError, ValueError):
                    rowspan = 1

                for dc in range(colspan):
                    col = c_idx + dc
                    row_map[col] = text if dc == 0 else ""
                    for dr in range(1, rowspan):
                        pending_rowspans[(r_idx + dr, col)] = text if dc == 0 else ""

                c_idx += colspan

            if row_map:
                max_cols = max(max_cols, max(row_map.keys()) + 1)
            rows.append(row_map)

        return [[row_map.get(c, "") for c in range(max_cols)] for row_map in rows]

    def __find_header_row(self, grid: list[list[str]]) -> tuple[int | None, dict[str, tuple[int, int]] | None]:
        """
        Finds the header row containing all required headers and maps each header name
        to a [start, end) column range so empty phantom columns (e.g. between Note and Firma) are merged.
        """
        for idx, row in enumerate(grid):
            normalized = [cell.strip().lower() for cell in row]
            if not self.__required_headers_lower.issubset(set(normalized)):
                continue

            non_empty_indices = [i for i, val in enumerate(normalized) if val]
            col_spans: dict[str, tuple[int, int]] = {}
            for pos, start_col in enumerate(non_empty_indices):
                end_col = non_empty_indices[pos + 1] if pos + 1 < len(non_empty_indices) else len(row)
                header_name = normalized[start_col]
                if header_name not in col_spans:
                    col_spans[header_name] = (start_col, end_col)

            return idx, col_spans

        return None, None

    @staticmethod
    def __get_cell(row: list[str], col_spans: dict[str, tuple[int, int]], header_key: str) -> str:
        start, end = col_spans[header_key]
        parts = [row[c].strip() for c in range(start, min(end, len(row))) if row[c].strip()]
        return " ".join(parts)

    def __parse_rows(self, rows: list[list[str]], col_spans: dict[str, tuple[int, int]]) -> list[Variation]:
        def fix_teacher_name(name: str) -> str:
            cleaned = re.sub(r'\bpag\s*\d+\s*/\s*\d+\b', '', name, flags=re.IGNORECASE)
            fixed = (cleaned.split('-')[0]
                     .replace('_', ' ')
                     .replace('一', '-')
                     .replace('.', '')
                     .replace("=", '-')
                     .replace('二', '-')
                     .replace("…", '').strip())

            if name == 'nan':
                return '-'

            return fixed if fixed else '-'

        def fix_class_name(name: str) -> str:
            """
            Normalize OCR confusions after the leading year digit (e.g. '51'/'5l' -> '5I',
            without calling .upper() first which would turn '5l' into '5L').
            """
            if len(name) < 2:
                return name

            replacements = {
                '1': 'I',
                'l': 'I',
                '|': 'I',
                '!': 'I',
            }

            chars = list(name)
            for i in range(1, len(chars)):
                if chars[i] in replacements:
                    chars[i] = replacements[chars[i]]

            return ''.join(chars)

        variations: list[Variation] = []
        for row in rows:
            hour_raw = self.__get_cell(row, col_spans, 'ora')
            try:
                hour = int(hour_raw)
            except ValueError:
                continue

            notes = self.__get_cell(row, col_spans, 'note') or None

            variation = Variation(
                hour=hour,
                class_name=fix_class_name(self.__get_cell(row, col_spans, 'classe')),
                classroom=self.__get_cell(row, col_spans, 'aula'),
                teacher=fix_teacher_name(self.__get_cell(row, col_spans, 'docente assente')),
                substitute_1=fix_teacher_name(self.__get_cell(row, col_spans, 'sostituto 1')),
                substitute_2=fix_teacher_name(self.__get_cell(row, col_spans, 'sostituto 2')),
                notes=notes,
                ocr=True
            )

            variations.append(variation)

        return variations
