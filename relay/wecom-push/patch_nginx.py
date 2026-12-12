#!/usr/bin/env python3
"""把 /wecom/ 反代到本机 8090；只改一次，重复执行安全。"""
from pathlib import Path

p = Path("/etc/nginx/sites-enabled/meter-public")
s = p.read_text("utf-8")
snippet = """    location /wecom/ {
        proxy_pass http://127.0.0.1:8090/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 30s;
    }

"""
if "location /wecom/" not in s:
    old = "    location / {\n        return 404;\n    }"
    if old not in s:
        raise SystemExit("找不到 location / 锚点，未修改")
    s = s.replace(old, snippet + old, 1)
    p.write_text(s, "utf-8")
    print("inserted")
else:
    print("already present")
