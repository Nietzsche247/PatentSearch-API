"""Gunicorn settings for the PatentRef API (release AS, PatentRef 1.33.0).

The API's unit (patentref ops/systemd/patentref-api.service) starts gunicorn in this folder, /srv/api/PatentSearch-API, and names
no config file, so gunicorn reads ./gunicorn.conf.py when it starts and again at every reload (SIGHUP, systemctl reload
patentref-api, the reload every release and data swap sends): a change here takes effect without a restart. Settings on the unit's
command line (binds, workers, threads, timeout, logs) win over this file. Keep this file to plain assignments: a reload that
cannot read it stops the master.

limit_request_line: the longest HTTP request line gunicorn takes, 4094 bytes by default; 8190 is the most it allows. GET
/api/v1/lapse/similar/?text= takes up to 4,000 characters (openapi.json, maxLength 4000), and a 4,000-character English text with
ordinary punctuation makes a request line of about 4,235 bytes once URL-encoded, which gunicorn refused with 400 "Request Line is
too large" (the skills recheck of 2026-12-23). The web server in front (Caddy) takes request lines far longer than this.
"""
limit_request_line = 8190
