import csv
import io
import os
import threading
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, Response, stream_with_context

from scraper import get_db, save_leads, search_with_api, search_without_api

load_dotenv()

BASE_DIR = Path(__file__).parent
DB_PATH = str(BASE_DIR / "data" / "leads.db")
Path(BASE_DIR / "data").mkdir(exist_ok=True)

app = Flask(__name__)

# Ensure DB + table exist on startup
get_db(DB_PATH).close()

# ── Search jobs (SSE progress) ────────────────────────────────────────────────
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _run_search(job_id: str, niche: str, location: str, api_key: str, scrape_emails: bool):
    def push(msg: str, done: bool = False, leads: list | None = None):
        with _jobs_lock:
            _jobs[job_id]["messages"].append({"text": msg, "done": done, "leads": leads or []})

    push(f"Buscando '{niche}' em '{location}'...")
    try:
        if api_key:
            push("Usando Google Places API...")
            leads = search_with_api(niche, location, api_key, scrape_emails)
        else:
            push("Sem chave de API — usando busca no Google...")
            leads = search_without_api(niche, location, scrape_emails)

        push(f"{len(leads)} negócios encontrados. Salvando...")
        saved = save_leads(DB_PATH, leads)
        push(f"Pronto! {saved} novos leads salvos.", done=True, leads=leads)
    except Exception as e:
        push(f"Erro: {str(e)}", done=True)


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/")
def index():
    return render_template("index.html")


@app.post("/api/search")
def start_search():
    data = request.get_json(force=True)
    niche = (data.get("niche") or "").strip()
    location = (data.get("location") or "").strip()
    api_key = (data.get("api_key") or os.getenv("GOOGLE_MAPS_API_KEY") or "").strip()
    scrape_emails = data.get("scrape_emails", True)

    if not niche or not location:
        return jsonify({"error": "Nicho e localização são obrigatórios."}), 400

    import uuid
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[job_id] = {"messages": [], "done": False}

    t = threading.Thread(target=_run_search, args=(job_id, niche, location, api_key, scrape_emails), daemon=True)
    t.start()
    return jsonify({"job_id": job_id})


@app.get("/api/progress/<job_id>")
def progress(job_id: str):
    def generate():
        last = 0
        import time
        while True:
            with _jobs_lock:
                msgs = _jobs.get(job_id, {}).get("messages", [])
            for msg in msgs[last:]:
                import json
                yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"
                last += 1
                if msg.get("done"):
                    return
            time.sleep(0.4)

    return Response(stream_with_context(generate()), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/leads")
def list_leads():
    niche = request.args.get("niche", "")
    location = request.args.get("location", "")
    only_with_email = request.args.get("only_email", "false") == "true"
    page = int(request.args.get("page", 1))
    per_page = int(request.args.get("per_page", 50))

    conn = get_db(DB_PATH)
    clauses, params = [], []
    if niche:
        clauses.append("niche LIKE ?")
        params.append(f"%{niche}%")
    if location:
        clauses.append("location LIKE ?")
        params.append(f"%{location}%")
    if only_with_email:
        clauses.append("emails != ''")

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = conn.execute(f"SELECT COUNT(*) FROM leads {where}", params).fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM leads {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
        params + [per_page, (page - 1) * per_page],
    ).fetchall()
    conn.close()

    leads = [dict(r) for r in rows]
    return jsonify({"total": total, "page": page, "per_page": per_page, "leads": leads})


@app.delete("/api/leads/<int:lead_id>")
def delete_lead(lead_id: int):
    conn = get_db(DB_PATH)
    conn.execute("DELETE FROM leads WHERE id=?", (lead_id,))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.delete("/api/leads")
def clear_leads():
    niche = request.args.get("niche", "")
    location = request.args.get("location", "")
    conn = get_db(DB_PATH)
    if niche or location:
        clauses, params = [], []
        if niche:
            clauses.append("niche LIKE ?")
            params.append(f"%{niche}%")
        if location:
            clauses.append("location LIKE ?")
            params.append(f"%{location}%")
        conn.execute("DELETE FROM leads WHERE " + " AND ".join(clauses), params)
    else:
        conn.execute("DELETE FROM leads")
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


@app.get("/api/export")
def export_csv():
    niche = request.args.get("niche", "")
    location = request.args.get("location", "")
    only_with_email = request.args.get("only_email", "false") == "true"

    conn = get_db(DB_PATH)
    clauses, params = [], []
    if niche:
        clauses.append("niche LIKE ?")
        params.append(f"%{niche}%")
    if location:
        clauses.append("location LIKE ?")
        params.append(f"%{location}%")
    if only_with_email:
        clauses.append("emails != ''")

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT name, niche, location, address, phone, website, emails, rating, reviews, maps_url, created_at "
        f"FROM leads {where} ORDER BY created_at DESC",
        params,
    ).fetchall()
    conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Nome", "Nicho", "Localização", "Endereço", "Telefone", "Site", "Emails", "Nota", "Avaliações", "Google Maps", "Capturado em"])
    for row in rows:
        writer.writerow(list(row))

    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=leads.csv"},
    )


@app.get("/api/niches")
def list_niches():
    conn = get_db(DB_PATH)
    rows = conn.execute("SELECT DISTINCT niche FROM leads ORDER BY niche").fetchall()
    conn.close()
    return jsonify([r[0] for r in rows])


@app.get("/api/locations")
def list_locations():
    conn = get_db(DB_PATH)
    rows = conn.execute("SELECT DISTINCT location FROM leads ORDER BY location").fetchall()
    conn.close()
    return jsonify([r[0] for r in rows])


if __name__ == "__main__":
    app.run(debug=True, port=5000, threaded=True)
