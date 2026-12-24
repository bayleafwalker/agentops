"""Disposable canonical Git remote: anonymous smart HTTP over TLS, protected main."""
import http.server
import os
import ssl
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT, PORT, CERT, KEY = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def backend(self):
        url = urlsplit(self.path)
        length = self.headers.get('Content-Length')
        if self.headers.get('Transfer-Encoding') == 'chunked':
            chunks = []
            while True:
                size = int(self.rfile.readline().split(b';')[0], 16)
                chunks.append(self.rfile.read(size)); self.rfile.readline()
                if not size: break
            body = b''.join(chunks)
        else:
            body = self.rfile.read(int(length or 0))
        env = {'PATH':os.defpath, 'GIT_PROJECT_ROOT':str(ROOT), 'GIT_HTTP_EXPORT_ALL':'1', 'REQUEST_METHOD':self.command,
               'PATH_INFO':url.path, 'QUERY_STRING':url.query, 'CONTENT_TYPE':self.headers.get('Content-Type', ''),
               'CONTENT_LENGTH':str(len(body)), 'REMOTE_ADDR':'127.0.0.1', 'REMOTE_USER':'disposable-publisher',
               'HTTP_CONTENT_ENCODING':self.headers.get('Content-Encoding', ''),
               'GIT_PROTOCOL':self.headers.get('Git-Protocol', '')}
        reply = subprocess.run(['git', 'http-backend'], input=body, env=env, capture_output=True).stdout
        head, _, content = reply.partition(b'\r\n\r\n')
        status, headers = 200, []
        for line in head.decode().split('\r\n'):
            name, _, value = line.partition(': ')
            if name.lower() == 'status': status = int(value.split()[0])
            elif name: headers.append((name, value))
        self.send_response(status)
        for name, value in headers: self.send_header(name, value)
        self.send_header('Content-Length', str(len(content))); self.end_headers()
        self.wfile.write(content)

    do_GET = do_POST = backend
    def log_message(self, *args): pass


server = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); context.load_cert_chain(CERT, KEY)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
