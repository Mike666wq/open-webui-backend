#!/usr/bin/env python3
"""Host-side controller for the existing Macmini ASR gateway container."""

import hmac
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ADDRESS = ('172.23.0.1', 8790)
DOCKER = '/usr/bin/docker'
CONTAINER = 'macmini-asr'
DOCKER_ENV = {'DOCKER_HOST': 'unix:///var/run/docker.sock', 'LC_ALL': 'C'}
INSPECT = ('container', 'inspect', '--format', '{{json .State}}')
ACTION_TIMEOUT = 60
STATUS_TIMEOUT = 3
POLL_INTERVAL = 1
STARTING_DETAIL = 'Macmini ASR 网关仍在启动，等待健康检查超时'
ROUTES = {'/status': 'GET', '/start': 'POST', '/stop': 'POST'}
LOGGER = logging.getLogger(__name__)


class ControllerError(Exception):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ControllerError(504, 'Docker 操作超时')
    return seconds


def docker(args, deadline):
    try:
        result = subprocess.run(
            [DOCKER, *args, CONTAINER],
            env=DOCKER_ENV,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=remaining(deadline),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ControllerError(504, 'Docker 操作超时') from None
    except OSError:
        raise ControllerError(503, 'Docker 不可用') from None

    remaining(deadline)
    if result.returncode:
        stderr = result.stderr.lower()
        if b'no such container:' in stderr or b'no such object:' in stderr:
            raise ControllerError(404, 'Macmini ASR 网关容器不存在')
        if any(message in stderr for message in (
            b'cannot connect to the docker daemon',
            b'error during connect',
            b'dial unix',
            b'permission denied while trying to connect',
        )):
            raise ControllerError(503, 'Docker 不可用')
        raise ControllerError(502, 'Macmini ASR 网关的 Docker 操作失败')
    return result.stdout


def inspect(deadline):
    try:
        state = json.loads(docker(INSPECT, deadline))
        status = state['Status']
        health = (state.get('Health') or {}).get('Status')
        if status == 'running':
            return ('starting' if health == 'starting' else 'running', health == 'healthy')
        if status == 'restarting':
            return 'starting', False
        if status in ('created', 'exited', 'dead'):
            return 'stopped', False
        if status in ('paused', 'removing'):
            return 'unknown', False
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    raise ControllerError(502, '无法读取 Macmini ASR 网关容器状态')


class Controller:
    def __init__(self):
        self.lock = threading.Lock()
        self.operation = None
        self.generation = 0
        self.observed = None

    @staticmethod
    def snapshot(state, healthy):
        return {
            'state': state,
            'healthy': healthy,
            'since': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        }

    def record(self, state, healthy):
        # The caller holds the lock. Health changes do not reset the state timestamp.
        if self.observed is None or self.observed['state'] != state:
            self.observed = self.snapshot(state, healthy)
        self.observed['healthy'] = healthy
        return dict(self.observed)

    def status(self):
        deadline = time.monotonic() + STATUS_TIMEOUT
        while True:
            with self.lock:
                if self.operation is not None:
                    return self.operation
                generation = self.generation

            try:
                state, healthy = inspect(deadline)
            except ControllerError:
                with self.lock:
                    if self.operation is not None:
                        return self.operation
                raise

            with self.lock:
                if self.operation is not None:
                    return self.operation
                # An action may have completed while Docker was answering the status probe.
                if generation == self.generation:
                    return self.record(state, healthy)

    def mutate(self, action):
        deadline = time.monotonic() + ACTION_TIMEOUT
        transition = 'starting' if action == 'start' else 'stopping'
        with self.lock:
            if self.operation is not None:
                if self.operation['state'] == transition:
                    return 200, self.operation
                return 409, {**self.operation, 'detail': 'Macmini ASR 网关正在执行另一项操作'}
            self.generation += 1
            self.operation = operation = self.snapshot(transition, False)

        try:
            state, healthy = inspect(deadline)
            if action == 'stop':
                if state != 'stopped':
                    docker(('stop', '-t', '15'), deadline)
                    state, healthy = inspect(deadline)
                    if state != 'stopped':
                        raise ControllerError(502, 'Macmini ASR 网关未停止')
            elif not healthy:
                if state == 'stopped':
                    docker(('start',), deadline)
                elif state == 'unknown':
                    raise ControllerError(502, '无法启动状态未知的 Macmini ASR 网关')
                while not healthy:
                    state, healthy = inspect(deadline)
                    if not healthy:
                        time.sleep(min(POLL_INTERVAL, remaining(deadline)))

            with self.lock:
                result = self.record(state, healthy)
            LOGGER.info('ASR %s completed', action)
            return 200, result
        except ControllerError as exc:
            if action == 'start' and exc.code == 504:
                LOGGER.warning('ASR start timed out')
                return 504, {**operation, 'detail': STARTING_DETAIL}
            raise
        finally:
            with self.lock:
                self.operation = None


class RequestHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, _format, *_args):
        # The default logger can print raw request lines and parser error messages.
        pass

    def send_error(self, code, message=None, explain=None):
        self.respond(code, {'detail': '无效的 HTTP 请求'})

    def respond(self, code, body, headers=()):
        encoded = json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(encoded)))
        self.send_header('Connection', 'close')
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True
        if getattr(self, 'command', None) != 'HEAD':
            self.wfile.write(encoded)

    def parse_request(self):
        if not super().parse_request():
            return False

        auth = self.headers.get_all('Authorization', [])
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode('latin-1'), self.server.authorization):
            self.respond(401, {'detail': '认证失败'}, (('WWW-Authenticate', 'Bearer'),))
            return False

        # Compare the raw target since BaseHTTPRequestHandler normalizes leading slashes.
        target = self.requestline.split()[1]
        method = ROUTES.get(target)
        if method is None:
            self.respond(404, {'detail': '接口不存在'})
            return False
        if self.command != method:
            self.respond(405, {'detail': '请求方法不受支持'}, (('Allow', method),))
            return False
        if self.headers.defects:
            self.send_error(400)
            return False
        if (
            self.headers.get_all('Content-Length', []) not in ([], ['0'])
            or 'Transfer-Encoding' in self.headers
            or 'Expect' in self.headers
        ):
            self.respond(400, {'detail': '接口不接受请求体'})
            return False
        return True

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def dispatch(self):
        try:
            if self.path == '/status':
                code, body = 200, self.server.controller.status()
            else:
                code, body = self.server.controller.mutate(self.path[1:])
        except ControllerError as exc:
            LOGGER.warning('ASR %s failed with HTTP %d', self.path, exc.code)
            code = exc.code
            body = {'state': 'unknown', 'healthy': False, 'since': None, 'detail': exc.detail}
        self.respond(code, body)


class ControllerServer(ThreadingHTTPServer):
    def __init__(self, address, token):
        self.authorization = b'Bearer ' + token.encode('ascii')
        self.controller = Controller()
        super().__init__(address, RequestHandler)

    def handle_error(self, request, client_address):
        LOGGER.warning('ASR controller could not complete an HTTP request')


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    token = os.environ.pop('ASR_CONTROLLER_TOKEN', '')
    if re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', token) is None:
        LOGGER.error('ASR_CONTROLLER_TOKEN is missing or invalid')
        return 78
    try:
        with ControllerServer(ADDRESS, token) as server:
            LOGGER.info('ASR controller listening on %s:%d', *ADDRESS)
            server.serve_forever()
    except OSError as exc:
        LOGGER.error('ASR controller could not open its listener (errno %s)', exc.errno)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
