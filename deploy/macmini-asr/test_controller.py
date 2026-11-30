import http.client
import json
import os
import subprocess
import threading
import unittest
from unittest.mock import patch

import controller


class ControllerHTTPTests(unittest.TestCase):
    def setUp(self):
        self.server = controller.ControllerServer(('127.0.0.1', 0), 'test-token')
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        self.worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, headers=None, body=None, extra_headers=()):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        try:
            if headers is None:
                headers = {'Authorization': 'Bearer test-token'}
            connection.putrequest(method, path)
            for name, value in (*headers.items(), *extra_headers):
                connection.putheader(name, value)
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    @patch.object(controller, 'docker')
    def test_strict_request_validation(self, docker):
        for method, path, headers, extra, status in (
            ('GET', '/status', {}, (), 401),
            ('POST', '/start', {'Authorization': 'Bearer bad-token'}, (), 401),
            ('POST', '/stop', None, (('Authorization', 'Bearer test-token'),), 401),
            ('POST', '//start', None, (), 404),
            ('POST', '/%73tart', None, (), 404),
            ('POST', '/start?container=other', None, (), 404),
            ('POST', 'http://127.0.0.1/start', None, (), 404),
            ('POST', '/status', None, (), 405),
            ('GET', '/start', None, (), 405),
            ('PUT', '/stop', None, (), 405),
            ('POST', '/start', None, (('Content-Length', '1'),), 400),
            ('POST', '/stop', None, (('Content-Length', '0'), ('Content-Length', '0')), 400),
            ('POST', '/stop', None, (('Transfer-Encoding', 'chunked'),), 400),
            ('POST', '/start', None, (('Expect', '100-continue'),), 400),
        ):
            with self.subTest(method=method, path=path, headers=headers, extra=extra):
                self.assertEqual(self.request(method, path, headers, extra_headers=extra)[0], status)
        docker.assert_not_called()

    @patch.object(controller, 'inspect')
    def test_wire_response_and_idempotent_actions(self, inspect):
        inspect.side_effect = [('running', True)] * 2 + [('stopped', False)] * 2
        with patch.object(controller, 'docker') as docker:
            status = self.request('GET', '/status')
            self.assertEqual(status, self.request('POST', '/start', extra_headers=(('Content-Length', '0'),)))
            self.assertEqual(status[0], 200)
            self.assertEqual(set(status[1]), {'state', 'healthy', 'since'})
            self.assertEqual(status[1]['state'], 'running')
            self.assertTrue(status[1]['healthy'])
            self.assertTrue(status[1]['since'].endswith('+00:00'))
            self.assertEqual(self.request('POST', '/stop'), self.request('POST', '/stop'))
            docker.assert_not_called()

    @patch.object(controller, 'inspect', return_value=('stopped', False))
    @patch.object(controller, 'docker')
    def test_status_during_action_and_mutation_serialization(self, docker, _inspect):
        for action, transition, opposite, args in (
            ('start', 'starting', 'stop', ('start',)),
            ('stop', 'stopping', 'start', ('stop', '-t', '15')),
        ):
            with self.subTest(action=action):
                _inspect.side_effect = ([('stopped', False), ('running', True)] if action == 'start'
                                        else [('running', True), ('stopped', False)])
                entered = threading.Event()
                release = threading.Event()
                results = []

                def run_docker(command, _deadline):
                    self.assertEqual(command, args)
                    entered.set()
                    if not release.wait(2):
                        raise AssertionError('test did not release Docker action')

                docker.reset_mock(side_effect=True)
                docker.side_effect = run_docker
                action_thread = threading.Thread(target=lambda: results.append(self.request('POST', '/' + action)))
                action_thread.start()
                try:
                    self.assertTrue(entered.wait(2))
                    code, body = self.request('GET', '/status')
                    self.assertEqual((code, body['state'], body['healthy']), (200, transition, False))
                    self.assertEqual(self.request('POST', '/' + action), (200, body))
                    self.assertEqual(self.request('POST', '/' + opposite)[0], 409)
                finally:
                    release.set()
                    action_thread.join(2)
                self.assertEqual(results[0][0], 200)
                self.assertEqual(results[0][1]['state'], 'running' if action == 'start' else 'stopped')
                docker.assert_called_once()

    def test_http_error_is_sanitized(self):
        with patch.object(controller.subprocess, 'run') as run:
            run.return_value = subprocess.CompletedProcess([], 1, b'', b'No such container: secret')
            with self.assertLogs(controller.LOGGER, level='WARNING') as logs:
                code, body = self.request('GET', '/status')
            self.assertEqual((code, body['state'], body['since']), (404, 'unknown', None))
            self.assertNotIn('secret', body['detail'])
            self.assertNotIn('secret', ''.join(logs.output))


class DockerTests(unittest.TestCase):
    @patch.object(controller.time, 'monotonic', return_value=100)
    @patch.object(controller.subprocess, 'run')
    def test_fixed_docker_command_and_isolated_environment(self, run, _clock):
        run.return_value = subprocess.CompletedProcess([], 0, b'{"Status":"running","Health":{"Status":"healthy"}}', b'')
        with patch.dict(os.environ, {'DOCKER_HOST': 'tcp://unexpected:1234', 'ASR_CONTROLLER_TOKEN': 'secret'}):
            self.assertEqual(controller.inspect(103), ('running', True))
        run.assert_called_once_with(
            ['/usr/bin/docker', 'container', 'inspect', '--format', '{{json .State}}', 'macmini-asr'],
            env={'DOCKER_HOST': 'unix:///var/run/docker.sock', 'LC_ALL': 'C'},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=3, check=False,
        )

    @patch.object(controller.subprocess, 'run')
    def test_docker_errors_are_mapped(self, run):
        for error, code in (
            (subprocess.TimeoutExpired([], 1), 504),
            (FileNotFoundError(), 503),
            (subprocess.CompletedProcess([], 1, b'', b'Cannot connect to the Docker daemon'), 503),
            (subprocess.CompletedProcess([], 1, b'', b'unexpected diagnostic'), 502),
            (subprocess.CompletedProcess([], 0, b'{"Status":"unsupported"}', b''), 502),
        ):
            with self.subTest(error=error):
                run.reset_mock(return_value=True, side_effect=True)
                if isinstance(error, Exception):
                    run.side_effect = error
                else:
                    run.return_value = error
                with self.assertRaises(controller.ControllerError) as caught:
                    controller.inspect(controller.time.monotonic() + 1)
                self.assertEqual(caught.exception.code, code)

    @patch.object(controller.time, 'sleep')
    @patch.object(controller.time, 'monotonic')
    @patch.object(controller.subprocess, 'run')
    def test_start_uses_one_deadline_and_returns_starting_on_timeout(self, run, clock, sleep):
        instance = controller.Controller()
        clock.side_effect = [100, 100, 101, 101, 159, 159, 159.75, 159.75, 160]
        run.side_effect = [
            subprocess.CompletedProcess([], 0, b'{"Status":"exited"}', b''),
            subprocess.CompletedProcess([], 0, b'macmini-asr', b''),
            subprocess.CompletedProcess([], 0, b'{"Status":"running","Health":{"Status":"starting"}}', b''),
        ]
        with self.assertLogs(controller.LOGGER, level='WARNING'):
            code, body = instance.mutate('start')
        self.assertEqual((code, body['state'], body['healthy']), (504, 'starting', False))
        self.assertEqual(body['detail'], controller.STARTING_DETAIL)
        self.assertIsNone(instance.operation)
        self.assertEqual([call.kwargs['timeout'] for call in run.call_args_list], [60, 59, 1])
        self.assertEqual(run.call_args_list[1].args[0], ['/usr/bin/docker', 'start', 'macmini-asr'])
        sleep.assert_called_once_with(0.25)

    def test_invalid_token_fails_before_binding_without_logging_value(self):
        with patch.dict(os.environ, {'ASR_CONTROLLER_TOKEN': 'secret with spaces'}):
            with patch.object(controller, 'ControllerServer') as server:
                with self.assertLogs(controller.LOGGER, level='ERROR') as logs:
                    self.assertEqual(controller.main(), 78)
            server.assert_not_called()
            self.assertNotIn('secret', ''.join(logs.output))


if __name__ == '__main__':
    unittest.main()
