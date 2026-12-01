"""Email sending for SupleMix (Brevo HTTPS API; Render's free plan blocks SMTP). Pure standard library."""
import os, json, urllib.request, urllib.error
from html import escape

def otp_html(code: str, name: str, reset: bool = False) -> str:
    head = "Reset your password" if reset else "Verify your email"
    intro = ("we received a request to reset your SupleMix password. Enter this 6-digit code in the app to choose a new one." if reset
             else "welcome to SupleMix! Enter this 6-digit code in the app to finish creating your account.")
    ignore = ("If you didn’t ask to reset your password, you can safely ignore this email. Your password will not change." if reset
              else "If you didn’t create a SupleMix account, you can safely ignore this email.")
    box = ('<td style="width:46px;height:58px;background:#FFF9F3;border:1px solid #e6dccb;border-radius:12px;text-align:center;'
           'font:700 28px Arial,Helvetica,sans-serif;color:#055748">{}</td>')
    boxes = '<td width="8"></td>'.join(box.format(c) for c in code)
    return f"""<!doctype html><html><body style="margin:0;padding:0;background:#F0E5D0">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#F0E5D0;padding:32px 12px"><tr><td align="center">
<table role="presentation" width="480" cellpadding="0" cellspacing="0" style="max-width:480px;width:100%;background:#ffffff;border-radius:24px;overflow:hidden;font-family:Arial,Helvetica,sans-serif">
<tr><td align="center" style="background:#055748;padding:34px 24px"><div style="font-size:32px;font-weight:800;color:#ffffff;letter-spacing:-1px">Suple<span style="color:#9fd3c0">Mix</span></div>
<div style="color:#d7efe6;font-size:14px;margin-top:6px">Nutrition, mixed your way.</div></td></tr>
<tr><td style="padding:34px 30px 6px;color:#0F3D33"><h1 style="margin:0 0 10px;font-size:24px">{head}</h1>
<p style="margin:0;font-size:15px;line-height:1.6;color:#4d6159">Hi <b>{escape(name)}</b>, {intro}</p></td></tr>
<tr><td align="center" style="padding:22px 30px"><table role="presentation" cellpadding="0" cellspacing="0"><tr>{boxes}</tr></table></td></tr>
<tr><td style="padding:0 30px 26px;font-size:14px;line-height:1.6;color:#4d6159">This code expires in <b>10 minutes</b>. {ignore}</td></tr>
<tr><td style="background:#F0E5D0;padding:18px 30px;font-size:12px;line-height:1.5;color:#6E8179;text-align:center">🔒 Never share this code with anyone. SupleMix will never ask for it.<br>© SupleMix · Quezon City University</td></tr>
</table></td></tr></table></body></html>"""

def send_otp_email(to: str, name: str, code: str, reset: bool = False) -> None:
    key, sender = os.getenv("BREVO_API_KEY"), os.getenv("MAIL_FROM")
    if not key or not sender:                       # not configured: show the code in the server logs instead
        print(f"[DEV MODE] OTP for {to}: {code}  (set BREVO_API_KEY and MAIL_FROM to send real emails)")
        return
    what = "password reset" if reset else "verification"
    body = {"sender": {"name": "SupleMix", "email": sender}, "to": [{"email": to}], "subject": f"{code} is your SupleMix {what} code",
            "htmlContent": otp_html(code, name, reset), "textContent": f"Your SupleMix {what} code is {code}. It expires in 10 minutes."}
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=json.dumps(body).encode(),
                                 headers={"api-key": key, "content-type": "application/json", "accept": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except urllib.error.HTTPError as e:           # Brevo explains the refusal in the response body; show it in the logs
        raise RuntimeError(f"HTTP {e.code} from Brevo: {e.read().decode(errors='replace')[:300]}")
