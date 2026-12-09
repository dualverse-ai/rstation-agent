import copy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from gemini_stream import native_environment, tool_result_roles


def example():
    calls = [{'functionCall': {'name': 'read_file', 'id': i, 'args': {'Path': i}},
              'thoughtSignature': 'signed'} for i in ('a', 'b')]
    replies = [{'functionResponse': {'name': 'read_file', 'id': i, 'response': response}}
               for i, response in [('a', {'error': 'missing'}), ('b', {'output': 'value'})]]
    return {'contents': [{'role': 'model', 'parts': calls}, {'role': 'model', 'parts': replies}],
            'generationConfig': {'seed': 7}, 'tools': [{'functionDeclarations': [{'name': 'read_file'}]}]}


def test_repair_preserves_native_content_and_error():
    request = example()
    expected = copy.deepcopy(request)
    expected['contents'][1]['role'] = 'user'
    repaired = tool_result_roles(json.dumps(request).encode())
    assert json.loads(repaired) == expected
    assert tool_result_roles(repaired) == repaired


@pytest.mark.parametrize('defect', ['no_prior', 'different_name', 'reversed', 'duplicate', 'mixed',
                                    'unidentified', 'missing', 'already_user', 'extra'])
def test_other_shapes_are_preserved(defect):
    data = example()
    calls, replies = [turn['parts'] for turn in data['contents']]
    if defect == 'no_prior':
        data['contents'].pop(0)
    elif defect == 'different_name':
        replies[0]['functionResponse']['name'] = 'unrelated'
    elif defect == 'reversed':
        replies.reverse()
    elif defect == 'duplicate':
        calls[1]['functionCall']['id'] = replies[1]['functionResponse']['id'] = 'a'
    elif defect == 'mixed':
        replies.append({'text': 'native text'})
    elif defect == 'unidentified':
        replies[1]['functionResponse'].pop('id')
    elif defect == 'missing':
        replies.pop()
    elif defect == 'already_user':
        data['contents'][-1]['role'] = 'user'
    else:
        replies[0]['text'] = 'native text'
    encoded = json.dumps(data).encode()
    assert tool_result_roles(encoded) == encoded


def image_example(role='model'):
    request = example()
    calls, replies = request['contents']
    calls['parts'] = calls['parts'][1:]
    replies['parts'] = replies['parts'][1:]
    replies['role'] = role
    result = replies['parts'][0]['functionResponse']
    result['parts'] = [
        {'inlineData': {'mimeType': 'image/png', 'data': 'AAECAw=='}},
        {'inlineData': {'mimeType': 'image/jpeg', 'data': 'BAUGBw=='}},
    ]
    return request


@pytest.mark.parametrize('role', ['model', 'user'])
def test_compatibility_inline_images_follow_their_tool_result(role):
    request = image_example(role)
    request['contents'].append({'role': 'user', 'parts': [{'text': 'Continue.'}]})
    expected = copy.deepcopy(request)
    reply = expected['contents'][1]
    images = reply['parts'][0]['functionResponse'].pop('parts')
    reply['parts'].extend(images)
    reply['role'] = 'user'
    repaired = tool_result_roles(json.dumps(request).encode())
    assert json.loads(repaired) == expected
    assert tool_result_roles(repaired) == repaired


@pytest.mark.parametrize('variant', ['display_name', 'reference', 'blob_metadata', 'part_metadata',
                                     'response_metadata', 'nested_parts', 'nested_reference', 'non_image', 'bad_data',
                                     'empty_data', 'mixed', 'multiple_calls', 'multiple_results',
                                     'mismatched_id', 'wrong_role', 'reference_part'])
def test_compatibility_ambiguous_image_results_are_preserved(variant):
    request = image_example('user')
    calls, replies = request['contents']
    result = replies['parts'][0]['functionResponse']
    part = result['parts'][0]
    data = part['inlineData']
    if variant == 'display_name':
        data['displayName'] = 'fixture.png'
    elif variant == 'reference':
        data['$ref'] = 'fixture.png'
    elif variant == 'blob_metadata':
        data['metadata'] = {'kind': 'synthetic'}
    elif variant == 'part_metadata':
        part['thoughtSignature'] = 'opaque'
    elif variant == 'response_metadata':
        result['metadata'] = {'kind': 'synthetic'}
    elif variant == 'nested_parts':
        result['response']['parts'] = [{'text': 'already present'}]
    elif variant == 'nested_reference':
        result['response']['output'] = [{'$ref': 'fixture.png'}]
    elif variant == 'non_image':
        data['mimeType'] = 'audio/wav'
    elif variant == 'bad_data':
        data['data'] = '===='
    elif variant == 'empty_data':
        data['data'] = ''
    elif variant == 'mixed':
        result['parts'].append({'text': 'Image caption'})
    elif variant == 'multiple_calls':
        calls['parts'].insert(0, example()['contents'][0]['parts'][0])
    elif variant == 'multiple_results':
        replies['parts'].append({'text': 'Additional content'})
    elif variant == 'mismatched_id':
        result['id'] = 'different'
    elif variant == 'wrong_role':
        replies['role'] = 'other'
    else:
        result['parts'].append({'fileData': {'fileUri': 'gs://fixture/image.png'}})
    encoded = json.dumps(request).encode()
    assert tool_result_roles(encoded) == encoded


def test_compatibility_parallel_plain_text_and_image_results():
    request = example()
    calls, replies = request['contents']
    image_result = image_example()['contents'][1]['parts'][0]
    image_result['functionResponse']['id'] = 'c'
    calls['parts'].append({'functionCall': {'name': 'read_file', 'id': 'c', 'args': {'Path': 'c'}}})
    replies['parts'].append(image_result)
    replies['parts'][1]['functionResponse']['parts'] = [{'text': 'fixture\ud800'}]
    expected = copy.deepcopy(request)
    reply = expected['contents'][1]
    reply['role'] = 'user'
    converted = reply['parts'][1]['functionResponse']
    converted['response']['parts'] = converted.pop('parts')
    reply['parts'].extend(reply['parts'][2]['functionResponse'].pop('parts'))
    repaired = tool_result_roles(json.dumps(request).encode())
    assert json.loads(repaired) == expected
    assert tool_result_roles(repaired) == repaired


@pytest.mark.parametrize('variant', ['matched', 'duplicate', 'reordered', 'mismatched_name',
                                     'mismatched_id', 'image_metadata', 'response_ref'])
def test_compatibility_parallel_images_follow_their_own_results(variant):
    request = example()
    calls, replies = [turn['parts'] for turn in request['contents']]
    first, second = [reply['functionResponse'] for reply in replies]
    first['parts'] = image_example()['contents'][1]['parts'][0]['functionResponse']['parts']
    second['parts'] = [
        {'inlineData': {'mimeType': 'image/jpeg', 'data': 'CAkKCw=='}},
        {'inlineData': {'mimeType': 'image/png', 'data': 'DA0ODw=='}},
    ]
    if variant == 'duplicate':
        calls[1]['functionCall']['id'] = second['id'] = first['id']
    elif variant == 'reordered':
        calls.reverse()
    elif variant == 'mismatched_name':
        calls[1]['functionCall']['name'] = 'unrelated'
    elif variant == 'mismatched_id':
        calls[1]['functionCall']['id'] = 'unrelated'
    elif variant == 'image_metadata':
        first['parts'][0]['inlineData']['displayName'] = 'fixture.png'
    elif variant == 'response_ref':
        first['response']['output'] = [{'$ref': 'fixture.png'}]

    encoded = json.dumps(request).encode()
    repaired = tool_result_roles(encoded)
    if variant in ('duplicate', 'reordered', 'mismatched_name', 'mismatched_id'):
        assert repaired == encoded
        return
    expected = copy.deepcopy(request)
    reply = expected['contents'][1]
    reply['role'] = 'user'
    first_reply, second_reply = reply['parts']
    first_images = first_reply['functionResponse'].pop('parts') if variant == 'matched' else []
    second_images = second_reply['functionResponse'].pop('parts')
    reply['parts'] = [first_reply, *first_images, second_reply, *second_images]
    assert json.loads(repaired) == expected
    assert tool_result_roles(repaired) == repaired


def test_compatibility_text_results_keep_existing_conversion_and_surrogates():
    request = example()
    result = request['contents'][1]['parts'][0]['functionResponse']
    result['parts'] = [{'text': 'fixture\ud800'}]
    expected = copy.deepcopy(request)
    expected['contents'][1]['role'] = 'user'
    converted = expected['contents'][1]['parts'][0]['functionResponse']
    converted['response']['parts'] = converted.pop('parts')
    repaired = tool_result_roles(json.dumps(request).encode())
    assert json.loads(repaired) == expected
    assert tool_result_roles(repaired) == repaired


def test_only_compatibility_selects_role_correction(monkeypatch):
    import gemini_stream
    selected = []
    class Bridge:
        def __init__(self, upstream, *, transform_body=None, neon_xhigh=False, normalize_sse=True):
            self.url = 'http://127.0.0.1:42/fixture'
            selected.append((upstream, transform_body, neon_xhigh, normalize_sse))
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
    monkeypatch.setattr(gemini_stream, 'GeminiStream', Bridge)
    for host, compat, expected in [('provider.example', False, True), ('other.test', False, False),
                                   ('other.test', True, True), ('provider.example.example.test', False, False)]:
        route = 'https://' + host
        with native_environment('gemini', {'gemini_sse_compat': compat},
                                {'GOOGLE_GEMINI_BASE_URL': route,
                                 'RSTATION_GEMINI_TOOL_RESULT_HOSTS': 'provider.example'}) as env:
            assert bool(env) == expected
            if env:
                assert selected[-1] == (route, tool_result_roles if host == 'provider.example' else None, False, True)
