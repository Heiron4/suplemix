"""Food photo analysis with Google Gemini (standard library only)."""
import os, json, re, urllib.request, urllib.error

PROMPT = ("You are a nutrition assistant. Identify every distinct food or drink in this photo (include Filipino dishes) and estimate the portion shown. "
          'Reply with JSON only: {"items":[{"name":"short name","portion":"e.g. 1 cup","calories":0,"protein":0,"carbs":0,"fat":0,"confidence":0.0}]}. '
          'Calories are kcal; protein, carbs and fat are grams for the whole portion shown; confidence is 0 to 1. If there is no food, reply {"items":[]}.')
MODELS = [m for m in (os.getenv("GEMINI_MODEL"), "gemini-3.5-flash-lite", "gemini-3.5-flash") if m]

class VisionError(Exception):
    def __init__(self, msg, status=502): super().__init__(msg); self.status = status

def _num(x, hi, nd=1):
    try: return round(min(max(float(x), 0.0), hi), nd)
    except (TypeError, ValueError): return 0.0

def parse_items(text: str) -> list:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try: data = json.loads(text)
    except ValueError: raise VisionError("The AI answer could not be read. Please try again.")
    items = data.get("items") if isinstance(data, dict) else data
    out = []
    for it in (items if isinstance(items, list) else [])[:8]:
        name = str(it.get("name", "")).strip()[:80] if isinstance(it, dict) else ""
        if name: out.append({"name": name, "portion": str(it.get("portion", ""))[:40], "calories": _num(it.get("calories"), 5000),
                             "protein": _num(it.get("protein"), 500), "carbs": _num(it.get("carbs"), 1000), "fat": _num(it.get("fat"), 500),
                             "confidence": _num(it.get("confidence"), 1, 2)})
    return out

def analyze(image_b64: str, mime: str) -> list:
    key = os.getenv("GEMINI_API_KEY")
    if not key: raise VisionError("Food photo recognition is not set up yet. Use food search or the barcode instead.", 503)
    body = json.dumps({"contents": [{"parts": [{"text": PROMPT}, {"inline_data": {"mime_type": mime, "data": image_b64}}]}],
                       "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"}}).encode()
    for model in MODELS:
        req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", data=body,
                                     headers={"x-goog-api-key": key, "content-type": "application/json"})
        try: raw = json.loads(urllib.request.urlopen(req, timeout=40).read())
        except urllib.error.HTTPError as e:
            print(f"Gemini {model} -> HTTP {e.code}: {e.read().decode(errors='replace')[:200]}")
            if e.code == 429: raise VisionError("The AI is busy right now. Please try again in a minute.", 429)
            continue
        except Exception as e:
            print("Gemini error:", e); continue
        parts = (raw.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if text.strip(): return parse_items(text)
    raise VisionError("The AI could not read this photo. Try again or use food search.", 502)
