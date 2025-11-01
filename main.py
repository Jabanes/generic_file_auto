from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import List, Dict, Any, Tuple
from PIL import Image, ImageDraw, ImageFont, ImageFilter
import io, zipfile, os, json
import arabic_reshaper
from bidi.algorithm import get_display
from fastapi import File, UploadFile, Form
from fastapi import Request

app = FastAPI(title="Automation Renderer Service")

# ----------- Data Models -----------

class BatchRequest(BaseModel):
    automationId: str                 # Folder name of the automation/client
    items: List[Dict[str, Any]]       # List of data objects (students, employees, etc.)
    zipName: str = "output.zip"       # Default name for the resulting ZIP file


# ----------- Utility Loaders -----------

def get_automation_dir(automation_id: str) -> str:
    """Return the path to the automation folder; raise an error if it doesn't exist."""
    automation_id = automation_id.strip()  # <-- Remove spaces/newlines
    base = os.path.join("clients", automation_id)
    if not os.path.exists(base):
        raise HTTPException(status_code=404, detail=f"Automation '{automation_id}' not found")
    return base


def load_fields_config(automation_id: str) -> Dict[str, Any]:
    """Load the automation's field configuration JSON."""
    path = os.path.join(get_automation_dir(automation_id), "fields_config.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_template_path(automation_id: str) -> str:
    """Return the path to the template file (png/jpg/pdf) for a given automation."""
    folder = get_automation_dir(automation_id)
    for fname in ["template.png", "template.jpg", "template.pdf"]:
        candidate = os.path.join(folder, fname)
        if os.path.exists(candidate):
            return candidate
    raise HTTPException(status_code=400, detail=f"No template found for automation {automation_id}")


# ----------- Font Utilities -----------

def _load_font(font_file: str, size: int, bold=False, italic=False) -> ImageFont.FreeTypeFont:
    """Attempt to load a specific font with style variations."""
    font_name, _ = os.path.splitext(font_file)
    style = ""
    if bold:
        style += "-Bold"
    if italic:
        style += "-Italic"
    for fname in [f"{font_name}{style}.ttf", f"{font_name}.ttf"]:
        try:
            return ImageFont.truetype(os.path.join("fonts", fname), size)
        except IOError:
            continue
    return ImageFont.load_default()


# ----------- Renderer -----------

def render_item(item: Dict[str, Any], config: Dict[str, Any], template_path: str, *, disable_glow: bool = False) -> bytes:
    """Render a single item using a clean copy of the template and strict config-driven fields."""
    # Always start from a fresh copy of the template
    base_img = Image.open(template_path).convert("RGBA")
    img = base_img.copy()
    draw = ImageDraw.Draw(img)

    # Iterate over config (authoritative fields), render only if value exists in item
    for key, cfg in config.items():
        if key not in item:
            continue

        raw_text = str(item[key])

        # Shape RTL text safely (Hebrew/Arabic). For pure LTR strings this is harmless.
        shaped = arabic_reshaper.reshape(raw_text)
        bidi_text = get_display(shaped)

        # Compute font that fits inside the box (if provided)
        font = fit_font_to_box(draw, bidi_text, cfg)

        x, y = cfg["pos"]
        align = cfg.get("align", "left")

        # Measure width for alignment
        bbox = draw.textbbox((0, 0), bidi_text, font=font)
        text_w = bbox[2] - bbox[0]

        if align == "center":
            x -= text_w // 2
        elif align == "right":
            x -= text_w

        # Optional glow (shadow-like). Can be disabled (e.g., for preview troubleshooting).
        if not disable_glow:
            glow = cfg.get("glow", {})
            if glow.get("enabled"):
                glow_layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
                gdraw = ImageDraw.Draw(glow_layer)

                # Use multiline_text to avoid “double-looking” glyph rasterization
                gdraw.multiline_text(
                    (x, y),
                    bidi_text,
                    font=font,
                    fill=glow.get("color", "#000000"),
                    spacing=cfg.get("line_spacing", 6),
                )
                radius = glow.get("radius", 6)
                glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius))

                # Apply opacity
                opacity = float(glow.get("opacity", 0.5))
                alpha = glow_layer.getchannel("A").point(lambda i: int(i * opacity))
                glow_layer.putalpha(alpha)

                img = Image.alpha_composite(img, glow_layer)
                draw = ImageDraw.Draw(img)  # refresh draw after compositing

        # Draw main text (multiline-safe)
        draw.multiline_text(
            (x, y),
            bidi_text,
            font=font,
            fill=cfg.get("fill", "#000000"),
            spacing=cfg.get("line_spacing", 6),
        )

    # Export as a single-page PDF
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PDF")
    buf.seek(0)
    return buf.read()



def fit_font_to_box(draw, text: str, cfg: Dict[str, Any]) -> ImageFont.FreeTypeFont:
    """Dynamically scale the font so the text fits inside the defined box width."""
    max_font = cfg.get("font_size", 24)
    min_font = cfg.get("min_font_size", 12)
    font_file = cfg["font"]
    box_width = cfg.get("box_width")
    if not box_width:
        return _load_font(font_file, max_font)

    margins = cfg.get("margins", {})
    effective = box_width - margins.get("left", 0) - margins.get("right", 0)

    size = max_font
    while size >= min_font:
        font = _load_font(font_file, size)
        w = draw.textbbox((0, 0), text, font=font)[2]
        if w <= effective:
            return font
        size -= 2
    return _load_font(font_file, min_font)


# ----------- Zip Builder -----------

def build_zip(files: List[Tuple[str, bytes]]) -> bytes:
    """Combine multiple files into an in-memory ZIP and return its bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in files:
            z.writestr(name, data)
    buf.seek(0)
    return buf.read()


# ----------- Endpoints -----------

@app.post("/run-automation-batch")
def run_automation_batch(payload: BatchRequest):
    """Execute a full automation batch for a given client/automation folder."""
    fields_config = load_fields_config(payload.automationId)
    template_path = get_template_path(payload.automationId)
    files = []

    for item in payload.items:
        pdf = render_item(item, fields_config, template_path)
        fname = f"{item.get('field1','item')}.pdf"
        files.append((fname, pdf))

    zip_bytes = build_zip(files)
    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{payload.zipName}"'},
    )


@app.get("/list-automations")
def list_automations():
    """Return a list of available automation folders (clients)."""
    return {
        "automations": [
            d for d in os.listdir("clients") if os.path.isdir(os.path.join("clients", d))
        ]
    }


@app.get("/status")
def status():
    """Simple health check endpoint."""
    return {"status": "ok", "message": "Automation renderer is running successfully."}



@app.post("/preview-automation")
async def preview_automation(request: Request):
    """
    Generate a single PDF preview exactly like /run-automation-batch,
    but instead of returning a ZIP, returns the first PDF directly.
    Expected body:
    {
      "automationId": "avi_cob",
      "items": [ { ...fields... } ]
    }
    """
    try:
        body = await request.json()
        automation_id = body.get("automationId")
        items = body.get("items", [])

        if not automation_id:
            raise HTTPException(status_code=400, detail="Missing automationId in request body")
        if not items:
            raise HTTPException(status_code=400, detail="Missing items array")

        # Load config and template
        fields_config = load_fields_config(automation_id)
        template_path = get_template_path(automation_id)

        # Render only the first item
        first_item = items[0]
        pdf_bytes = render_item(first_item, fields_config, template_path)

        # Return single PDF response
        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": 'inline; filename="preview.pdf"'},
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Preview generation failed: {e}")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
