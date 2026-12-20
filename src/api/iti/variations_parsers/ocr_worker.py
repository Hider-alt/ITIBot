import json
import os
import sys
import tempfile
from pathlib import Path

# Must be set before importing paddle/paddlex to keep CPU memory usage low
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("FLAGS_use_mkldnn", "0")
os.environ.setdefault("PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT", "0")

import numpy as np
import paddlex as px
import pypdfium2 as pdfium
import yaml
from paddlex.inference import PaddlePredictorOption

RESULT_PREFIX = "OCR_WORKER_RESULT:"


def _create_pipeline():
    base_yaml = Path(px.__file__).parent / "configs" / "pipelines" / "table_recognition.yaml"
    cfg = yaml.safe_load(base_yaml.read_text(encoding="utf-8"))

    # Use lightweight models tailored for Latin/Italian text and skip layout detection (~27 MB total vs ~1.25 GB default)
    cfg["use_layout_detection"] = False
    cfg["SubModules"]["TableStructureRecognition"]["model_name"] = "SLANet_plus"
    cfg["SubPipelines"]["DocPreprocessor"]["use_doc_orientation_classify"] = True
    cfg["SubPipelines"]["DocPreprocessor"]["use_doc_unwarping"] = False
    cfg["SubPipelines"]["GeneralOCR"]["SubModules"]["TextDetection"]["model_name"] = "PP-OCRv5_mobile_det"
    cfg["SubPipelines"]["GeneralOCR"]["SubModules"]["TextRecognition"]["model_name"] = "latin_PP-OCRv5_mobile_rec"

    pp_option = PaddlePredictorOption()
    # Disable oneDNN/MKL-DNN caching to cut peak RAM (~650 MB vs ~1.3+ GB) and avoid PaddlePaddle 3.3 PIR/oneDNN crashes
    pp_option.run_mode = "paddle"
    pp_option.cpu_threads = int(os.environ.get("OCR_CPU_THREADS", "2"))

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False, encoding="utf-8") as tmp_cfg:
        yaml.safe_dump(cfg, tmp_cfg)
        cfg_path = tmp_cfg.name

    try:
        return px.create_pipeline(pipeline=cfg_path, pp_option=pp_option)
    finally:
        try:
            os.remove(cfg_path)
        except OSError:
            pass


def _iter_pdf_pages_bgr(pdf_path: str, scale: float = 2.0):
    doc = pdfium.PdfDocument(pdf_path)
    try:
        for page in doc:
            bitmap = page.render(scale=scale, rotation=0)
            pil_image = bitmap.to_pil().convert("RGB")
            img_bgr = np.array(pil_image)[:, :, ::-1].copy()
            yield img_bgr
    finally:
        doc.close()


def extract_tables_html(pdf_path: str) -> list[str]:
    pipeline = _create_pipeline()
    tables_html: list[str] = []

    # Predict one page image at a time to avoid a PaddleX v1 bug where layout_det_res={} leaks onto page 2+
    for page_img in _iter_pdf_pages_bgr(pdf_path):
        for page_res in pipeline.predict(input=page_img):
            for table_res in page_res.get("table_res_list") or []:
                html = table_res.get("pred_html")
                if html:
                    tables_html.append(html)

    return tables_html


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: ocr_worker.py <pdf_path>", file=sys.stderr)
        return 2

    pdf_path = sys.argv[1]
    tables_html = extract_tables_html(pdf_path)
    payload = {"tables_html": tables_html}
    print(RESULT_PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
