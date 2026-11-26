"""Receives the site's contact form: POST /api/contact with a JSON body.

Body: {kind: "model"|"submit"|"general", code, email, message, page, website}
  kind     "model" = question about a listed model, "submit" = a model number to add
  website  honeypot field, hidden from people; a filled one is accepted silently and dropped

Each valid message is stored in the contact_requests table (see src/db.py), then an alert is
emailed to ALERT_EMAIL_TO. Mail goes through Resend when RESEND_API_KEY is set, otherwise
through SMTP (SMTP_USER + SMTP_PASSWORD; SMTP_HOST defaults to smtp.gmail.com, port 465).
The message is kept even when the alert fails; the failure is recorded in alert_error.
At most RATE_LIMIT messages per visitor per hour (visitors are told apart by a hash of their IP).
"""
import hashlib, json, os, re, smtplib, ssl, sys, urllib.request
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
import db

SITE = "https://minigt-prices.vercel.app"
MAX_BODY = 8192
RATE_LIMIT = 5
KINDS = {"model", "submit", "general"}
EMAIL_RE = re.compile(r"^[^@\s<>\"'(),;:\\\[\]]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,24}$")
CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 #./-]{0,39}$")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_schema_ready = False


def clean(v, n):
    return CTRL_RE.sub("", v if isinstance(v, str) else "").strip()[:n]


def validate(d):
    """(fields, error). fields is None with an error, or "spam" for a filled honeypot."""
    if not isinstance(d, dict):
        return None, "Invalid request."
    if clean(d.get("website"), 200):
        return "spam", None
    email = clean(d.get("email"), 254)
    if not EMAIL_RE.match(email):
        return None, "Please enter a valid email address."
    kind = d.get("kind") if d.get("kind") in KINDS else "general"
    code = clean(d.get("code"), 40).upper()
    if code and not CODE_RE.match(code):
        return None, "That model number doesn't look right."
    if kind == "submit" and not code:
        return None, "Please enter the model number."
    message = clean(d.get("message"), 2000).replace("\r\n", "\n").replace("\r", "\n")
    page = clean(d.get("page"), 200)
    return {"kind": kind, "code": code or None, "email": email, "message": message or None,
            "page": page if page.startswith("/") else None}, None


def ip_hash(headers):
    ip = (headers.get("x-forwarded-for") or headers.get("x-real-ip") or "").split(",")[0].strip()
    return hashlib.sha256(("minigt-contact:" + ip).encode()).hexdigest()[:32] if ip else None


def alert_text(f):
    what = {"model": "Question about a listed model", "submit": "Model number submitted",
            "general": "General message"}[f["kind"]]
    lines = [f"New message from the MiniGT price tracker contact form.", "",
             f"Type:    {what}",
             f"Model:   {f['code'] or '-'}",
             f"From:    {f['email']}  (reply to this email to answer them)",
             f"Page:    {SITE + f['page'] if f['page'] else '-'}", "",
             "Message:", f["message"] or "(no message)"]
    if f["code"] and f["kind"] == "model":
        lines += ["", f"Model page: {SITE}/cars/{f['code'].lower()}"]
    return "\n".join(lines) + "\n"


def send_alert(f):
    """Returns None when the alert was sent, otherwise the reason it wasn't."""
    to = os.environ.get("ALERT_EMAIL_TO", "").strip()
    if not to:
        return "ALERT_EMAIL_TO is not set"
    subject = "MiniGT tracker: new contact request" + (f" ({f['code']})" if f["code"] else "")
    text = alert_text(f)
    if os.environ.get("RESEND_API_KEY"):
        body = json.dumps({"from": os.environ.get("ALERT_EMAIL_FROM") or "MiniGT tracker <onboarding@resend.dev>",
                           "to": [to], "reply_to": f["email"], "subject": subject, "text": text}).encode()
        req = urllib.request.Request("https://api.resend.com/emails", data=body, method="POST", headers={
            "Authorization": "Bearer " + os.environ["RESEND_API_KEY"], "Content-Type": "application/json",
            "User-Agent": "minigt-prices-contact/1"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return None if 200 <= r.status < 300 else f"Resend answered {r.status}"
    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    if user and password:
        msg = EmailMessage()
        msg["From"] = os.environ.get("ALERT_EMAIL_FROM") or f"MiniGT tracker <{user}>"
        msg["To"] = to
        msg["Reply-To"] = f["email"]
        msg["Subject"] = subject
        msg.set_content(text)
        host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
        port = int(os.environ.get("SMTP_PORT") or 465)
        with smtplib.SMTP_SSL(host, port, timeout=10, context=ssl.create_default_context()) as s:
            s.login(user, password)
            s.send_message(msg)
        return None
    return "no mail provider configured (RESEND_API_KEY, or SMTP_USER and SMTP_PASSWORD)"


def handle(raw, headers):
    """(status, response dict) for one POST."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return 400, {"ok": False, "error": "Invalid request."}
    fields, error = validate(data)
    if error:
        return 400, {"ok": False, "error": error}
    if fields == "spam":
        return 200, {"ok": True}
    global _schema_ready
    ih = ip_hash(headers)
    with db.connect() as conn:
        if not _schema_ready:  # once per cold start: makes sure contact_requests exists
            conn.execute(db.SCHEMA)
            conn.commit()
            _schema_ready = True
        if ih:
            (recent,) = conn.execute("SELECT count(*) FROM contact_requests WHERE ip_hash = %s"
                                     " AND created_at > now() - interval '1 hour'", [ih]).fetchone()
            if recent >= RATE_LIMIT:
                return 429, {"ok": False, "error": "Too many messages. Please try again later."}
        (rid,) = conn.execute(
            "INSERT INTO contact_requests (kind, car_code, email, message, page, ip_hash, user_agent)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            [fields["kind"], fields["code"], fields["email"], fields["message"], fields["page"], ih,
             clean(headers.get("user-agent"), 300) or None]).fetchone()
        conn.commit()  # the message is safe before any mail is attempted
        try:
            problem = send_alert(fields)
        except Exception as ex:
            problem = f"{type(ex).__name__}: {ex}"[:300]
        if problem:
            print(f"contact {rid}: alert not sent: {problem}", file=sys.stderr)
        conn.execute("UPDATE contact_requests SET alert_sent = %s, alert_error = %s WHERE id = %s",
                     [problem is None, problem, rid])
        conn.commit()
    return 200, {"ok": True}


class handler(BaseHTTPRequestHandler):
    def _send(self, status, payload, extra=()):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if "application/json" not in (self.headers.get("content-type") or ""):
            return self._send(415, {"ok": False, "error": "Send JSON."})
        try:
            n = int(self.headers.get("content-length") or 0)
        except ValueError:
            n = -1
        if n <= 0 or n > MAX_BODY:
            return self._send(413 if n > MAX_BODY else 400, {"ok": False, "error": "Invalid request."})
        try:
            status, payload = handle(self.rfile.read(n), self.headers)
        except Exception as ex:  # database unreachable etc.
            print("contact failed:", repr(ex), file=sys.stderr)
            status, payload = 500, {"ok": False, "error": "Sorry, the message could not be sent. Please try again later."}
        self._send(status, payload)

    def do_GET(self):
        self._send(405, {"ok": False, "error": "Use POST."}, [("Allow", "POST")])
