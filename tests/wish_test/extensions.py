"""Exercise native extensions through the session CLI against local fixtures."""
import json
import shlex

from .server import ServerTestCase


def service_command(tool):
    if tool.endswith('_search'):
        return 'web_search'
    if tool.endswith('_fetch'):
        return 'web_fetch'
    if tool.endswith('_image') or tool in ('novelai_generate', 'bfl_generate', 'bfl_fill'):
        return 'image_generate'
    raise ValueError(f'No CLI category for {tool}')


class ExtensionTestCase(ServerTestCase):
    def command(self, sid, tool, args, success=True, *, failure_code=None):
        command = f'wish {service_command(tool)} call {tool} --json {shlex.quote(json.dumps(args))}'
        code, text = self.run_command(sid, command)
        if success:
            self.assertEqual(code, 0, text)
            return json.loads(text)
        if failure_code is None:
            self.assertNotEqual(code, 0, text)
        else:
            self.assertEqual(code, failure_code, text)
        return text
