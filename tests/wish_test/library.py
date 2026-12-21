"""Session resource catalog and its real browser sidebar, using only isolated local services."""
import json
import urllib.request

from .server import ServerTestCase


def pdf_bytes(padding=0, inherited=False):
    objects = [b'<< /Type /Catalog /Pages 2 0 R /Outlines 7 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>']
    for index, color in [(4, b'0.7 0.2 0.1'), (6, b'0.1 0.4 0.7')]:
        objects.append(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400] /Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> /Contents {index} 0 R >>'.encode())
        drawing = color + b' rg 30 30 240 340 re f 0 0 0 rg BT /F1 14 Tf 40 350 Td (Native page ' + str(index // 2 - 1).encode() + b') Tj ET'
        objects.append(b'<< /Length ' + str(len(drawing)).encode() + b' >>\nstream\n' + drawing + b'\nendstream')
    objects.extend([
        b'<< /Type /Outlines /First 8 0 R /Last 8 0 R /Count 2 >>',
        b'<< /Title (Chapter Two) /Parent 7 0 R /Dest [5 0 R /Fit] /First 9 0 R /Last 9 0 R /Count 1 >>',
        b'<< /Title (Back to Start) /Parent 8 0 R /Dest [3 0 R /Fit] >>',
    ])
    if inherited:
        resource = b'/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>'
        objects[1] = objects[1][:-2] + b' /MediaBox [0 0 300 400] /CropBox [10 10 290 390] /Rotate 90 /Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> /XObject << /Small 10 0 R /Unused 11 0 R >> >> >>'
        for index in [2, 4]:
            objects[index] = objects[index].replace(b'/MediaBox [0 0 300 400] ', b'').replace(resource, b'')
        drawing = b'q 1 0 0 1 0 0 cm /Small Do Q BT /F1 14 Tf 40 350 Td (Inherited text) Tj ET'
        objects[3] = b'<< /Length ' + str(len(drawing)).encode() + b' >>\nstream\n' + drawing + b'\nendstream'
        for width, height, data in [(1, 1, b'abc'), (2048, 1024, b'x' * (2048 * 1024 * 3))]:
            objects.append(f'<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /BitsPerComponent 8 /ColorSpace /DeviceRGB /Length {len(data)} >>\nstream\n'.encode() + data + b'\nendstream')
    if padding:
        objects.append(b'<< /Length ' + str(padding).encode() + b' >>\nstream\n' + b' ' * padding + b'\nendstream')
    body, offsets = b'%PDF-1.4\n', [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(body))
        body += f'{index} 0 obj\n'.encode() + obj + b'\nendobj\n'
    xref = len(body)
    body += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode()
    body += b''.join(f'{offset:010} 00000 n \n'.encode() for offset in offsets[1:])
    return body + f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode()


class LibraryTestCase(ServerTestCase):
    def upload(self, session, body):
        request = self.operator_request('POST', f'/api/sessions/{session}/resources', body,
                                        {'Authorization': 'Bearer test-secret'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request) as response:
            return json.load(response)['id']
