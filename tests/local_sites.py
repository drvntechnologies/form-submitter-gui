#!/usr/bin/env python3
"""Tiny local test site server for the form submitter. Serves several fake
small-business sites with different contact-form styles on localhost.

Usage: python3 tests/local_sites.py [port]   (default 8765)
Submitted data is appended to tests/submissions.jsonl so tests can verify it.
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

LOG = Path(__file__).resolve().parent / "submissions.jsonl"

PAGE = "<html><head><title>{title}</title></head><body>{body}</body></html>"

SITES = {
    # 1. classic form on homepage, redirects to thank-you page
    "/site1/": """<h1>Austin Plumbing Co</h1><p>Welcome.</p>
      <form method="post" action="/site1/send">
        <label>Your Name <input type="text" name="your-name"></label>
        <label>Your Email <input type="email" name="your-email" required></label>
        <label>Phone <input type="tel" name="phone"></label>
        <label>Message <textarea name="your-message"></textarea></label>
        <input type="submit" value="Send"></form>""",
    # 2. homepage with link to /contact-us, first/last name, subject, select, consent, honeypot; JS success message
    "/site2/": """<h1>Bella Salon</h1><nav><a href="/site2/about">About</a> <a href="/site2/contact-us">Contact Us</a></nav>
      <form role="search"><input type="search" name="s" placeholder="Search"></form>""",
    "/site2/contact-us": """<h1>Contact Bella Salon</h1>
      <form id="contact" method="post" action="/site2/send">
        <input type="text" name="_gotcha" style="display:none">
        <label for="fn">First Name</label><input id="fn" name="first_name">
        <label for="ln">Last Name</label><input id="ln" name="last_name">
        <label for="em">Email</label><input id="em" type="email" name="email" required>
        <label for="sj">Subject</label><input id="sj" name="subject">
        <label for="sv">Service</label><select id="sv" name="service"><option value="">Select...</option><option>Haircut</option><option>Color</option><option>General inquiry</option></select>
        <label for="cm">Comments</label><textarea id="cm" name="comments"></textarea>
        <label><input type="checkbox" name="consent" required> I agree to the privacy policy</label>
        <button type="submit">Send Message</button></form>
      <div id="ok"></div>
      <script>
      document.getElementById('contact').addEventListener('submit', async (e) => {
        e.preventDefault();
        const fd = new URLSearchParams(new FormData(e.target));
        await fetch('/site2/send', {method:'POST', body: fd});
        e.target.style.display = 'none';
        document.getElementById('ok').innerText = 'Thank you! Your message has been sent.';
      });
      <\/script>""",
    # 3. contact form protected by a (fake) reCAPTCHA widget
    "/site3/": """<h1>Joe's Roofing</h1><a href="/site3/contact">Contact</a>""",
    "/site3/contact": """<h1>Contact</h1><form method="post" action="/site3/send">
        <input name="name" placeholder="Name"><input type="email" name="email" placeholder="Email">
        <textarea name="message" placeholder="How can we help?"></textarea>
        <div class="g-recaptcha" data-sitekey="fake">[captcha placeholder]</div>
        <button type="submit">Submit</button></form>""",
    # 4. newsletter + login only -> no_form
    "/site4/": """<h1>Shop</h1>
      <form action="/subscribe"><input type="email" name="EMAIL" placeholder="Subscribe to newsletter"><button>Subscribe</button></form>
      <form action="/login"><input name="user"><input type="password" name="pass"><button>Login</button></form>
      <form role="search"><input type="text" name="q"></form>""",
    # 5. contact form that returns a validation error
    "/site5/": """<h1>Err Co</h1><a href="/site5/contact-us">Get in touch</a>""",
    "/site5/contact-us": """<form method="post" action="/site5/send">
        <label>Full name<input name="fullname"></label>
        <label>Email address<input type="email" name="email_address"></label>
        <label>Company<input name="company"></label>
        <label>Website<input type="url" name="website"></label>
        <label>Your enquiry<textarea name="enquiry"></textarea></label>
        <input type="submit" value="Submit"></form>""",
    # 6. manual-captcha test: fake captcha with a response textarea that a "human" fills (test only)
    "/site6/": """<h1>Manual Captcha Co</h1><form id="f" method="post" action="/site6/send">
        <input name="name" placeholder="Your name"><input type="email" name="email">
        <textarea name="message"></textarea>
        <div class="h-captcha" data-sitekey="fake"><textarea name="h-captcha-response" id="hcr" style="display:none"></textarea>
        <button type="button" id="solve" onclick="document.getElementById('hcr').value='0123456789012345678901234567890'">pretend solve</button></div>
        <button type="submit">Send</button></form>""",
}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_html(self, html, code=200):
        b = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = urlparse(self.path).path
        if p.endswith("/thanks"):
            return self.send_html(PAGE.format(title="Thanks", body="<h1>Thank you for contacting us!</h1><p>We'll be in touch soon.</p>"))
        if p in SITES:
            return self.send_html(PAGE.format(title=p, body=SITES[p]))
        if p.rstrip("/") + "/" in SITES:
            return self.send_html(PAGE.format(title=p, body=SITES[p.rstrip("/") + "/"]))
        return self.send_html("<h1>Not found</h1>", 404)

    def do_POST(self):
        p = urlparse(self.path).path
        n = int(self.headers.get("Content-Length", 0))
        data = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode(), keep_blank_values=True).items()}
        with open(LOG, "a") as f:
            f.write(json.dumps({"path": p, "data": data}) + "\n")
        if p.startswith("/site5/"):
            return self.send_html(PAGE.format(title="Error", body=SITES["/site5/contact-us"] + "<div class='error'>There was an error sending your message. Please try again.</div>"))
        site = p.split("/")[1]
        self.send_response(303)
        self.send_header("Location", f"/{site}/thanks")
        self.end_headers()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"Serving test sites on http://127.0.0.1:{port}/site1/ ... /site6/", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
