"""容器终态图片契约：只用合成路径，不执行工具代码或访问上游。"""
import copy
import unittest

from services.protocol.terminal_image_delivery import select_terminal_image_delivery


CONVERSATION_ID = 'container-conversation'
OUTPUT_PATH = '/mnt/data/final.png'
BINDINGS = {'request_id': 'request-1', 'turn_exchange_id': 'turn-1', 'working_turn_id': 'work-1'}


def message(message_id, role, content, **fields):
    return {'id': message_id, 'author': {'role': role}, 'content': content,
            'status': 'finished_successfully', 'recipient': 'all', 'metadata': {}, **fields}


def container_document(output=OUTPUT_PATH + ' (1024, 1024)\n'):
    # 实际历史使用 shell 文本而非 JSON；parent_id 不指向紧邻调用，不能据此新增错误约束。
    code = "bash -lc python - <<'PY'\nfrom PIL import Image\nsource='/mnt/data/input.png'\noutput='/mnt/data/final.png'\nimage=Image.open(source).convert('RGB')\nimage=image.resize((1024, 1024))\nimage.save(output)\nprint(output, Image.open(output).size)\nPY"
    call = message('container-call', 'assistant', {'content_type': 'code', 'language': 'unknown',
        'response_format_name': None, 'text': code}, recipient='container.exec',
        metadata={**BINDINGS, 'is_complete': True, 'parent_id': 'user-1'})
    result = message('container-result', 'tool', {'content_type': 'execution_output', 'text': output},
        author={'role': 'tool', 'name': 'container.exec'}, metadata={**BINDINGS, 'parent_id': 'user-1',
        'aggregate_result': {'status': 'success', 'messages': [], 'final_expression_output': output}})
    return {'conversation_id': CONVERSATION_ID, 'messages': [
        message('user-1', 'user', {'content_type': 'multimodal_text', 'parts': [
            {'content_type': 'image_asset_pointer', 'asset_pointer': 'sediment://file-input'}, 'edit']}),
        message('image-1', 'tool', {'content_type': 'multimodal_text', 'parts': [
            {'content_type': 'image_asset_pointer', 'asset_pointer': 'sediment://file-generated'}]},
            author={'role': 'tool', 'name': 'image_alias.generate'}, metadata={'image_gen_title': 'Synthetic image'}),
        call, result,
        message('thought', 'assistant', {'content_type': 'thoughts', 'thoughts': []}),
        message('recap', 'assistant', {'content_type': 'reasoning_recap', 'content': ''}),
        message('final', 'assistant', {'content_type': 'text', 'parts': ['']}, channel='final', end_turn=True),
    ]}


def select(document, **kwargs):
    return select_terminal_image_delivery(document, conversation_id=CONVERSATION_ID,
                                          submitted_message_id='user-1', **kwargs)


class ContainerTerminalDeliveryTests(unittest.TestCase):
    def test_accepts_observed_unique_container_output_without_mutation(self):
        for async_status in (None, 4):
            with self.subTest(async_status=async_status):
                doc = container_document();doc['async_status'] = async_status
                original = copy.deepcopy(doc)
                result = select(doc)
                self.assertIsNotNone(result)
                self.assertEqual(('container_output', 'container-result', OUTPUT_PATH, None),
                                 (result.kind, result.message_id, result.path, result.image_message))
                self.assertEqual(original, doc)

    def test_rejects_two_paths_and_invalid_path_or_extra_output(self):
        for output in ('/mnt/data/a.png\n/mnt/data/b.png', '/mnt/data/a.png /mnt/data/b.png',
                       'Saved /mnt/data/final.png', '/mnt/data/../secret.png',
                       '/mnt/data/%2e%2e/secret.png', '/mnt/data/%252e%252e/secret.png',
                       '/mnt/data/final.txt', '/mnt/data/final.png?query=1',
                       '/mnt/data/final.png\x00', '', 'Traceback: /mnt/data/final.png'):
            with self.subTest(output=output):
                self.assertIsNone(select(container_document(output)))

    def test_rejects_missing_mismatched_or_invalid_binding_ids(self):
        for key in BINDINGS:
            for index in (2, 3):
                doc = container_document();del doc['messages'][index]['metadata'][key]
                with self.subTest(key=key,index=index,missing=True):
                    self.assertIsNone(select(doc))
                for value in ('different', '', None, [], {}, True, 'x' * 129):
                    doc = container_document();doc['messages'][index]['metadata'][key] = value
                    with self.subTest(key=key,index=index,value=value):
                        self.assertIsNone(select(doc))
            doc = container_document()
            del doc['messages'][2]['metadata'][key];del doc['messages'][3]['metadata'][key]
            self.assertIsNone(select(doc))

    def test_requires_exact_matching_expression_and_success(self):
        for key, value in (('status', None), ('status', 'error'), ('status', 'running'),
                           ('messages', None), ('messages', {}),
                           ('messages', [{'message_type': 'stream', 'stream_name': 'stderr', 'text': 'error'}]),
                           ('final_expression_output', None), ('final_expression_output', '/mnt/data/other.png'),
                           ('final_expression_output', OUTPUT_PATH),
                           ('error', 'failed'), ('timeout_triggered', True), ('exit_code', 1)):
            with self.subTest(key=key,value=value):
                doc = container_document();doc['messages'][3]['metadata']['aggregate_result'][key] = value
                self.assertIsNone(select(doc))
        for key in ('status', 'messages', 'final_expression_output'):
            doc = container_document();del doc['messages'][3]['metadata']['aggregate_result'][key]
            self.assertIsNone(select(doc))

    def test_rejects_additional_output_parts(self):
        for parts in (['/mnt/data/other.png'], ['execution failed'],
                      [{'content_type': 'image_asset_pointer', 'asset_pointer': 'sediment://other'}]):
            with self.subTest(parts=parts):
                doc = container_document()
                doc['messages'][3]['content']['parts'] = parts
                self.assertIsNone(select(doc))

    def test_requires_successful_matching_adjacent_call(self):
        for mutation in ({'recipient': 'python'}, {'recipient': 'container.write_stdin'},
                         {'status': 'in_progress'}, {'author': {'role': 'user'}},
                         {'content': {'content_type': 'text', 'parts': ['code']}},
                         {'content': {'content_type': 'code', 'text': ''}},
                         {'content': {'content_type': 'code', 'text': 'x' * 262145}}):
            doc = container_document();doc['messages'][2].update(mutation)
            with self.subTest(mutation=list(mutation)):
                self.assertIsNone(select(doc))
        doc = container_document();del doc['messages'][2]
        self.assertIsNone(select(doc))
        doc = container_document()
        doc['messages'].insert(3, message('interposed', 'assistant', {'content_type': 'thoughts', 'thoughts': []}))
        self.assertIsNone(select(doc))

    def test_rejects_failed_incomplete_or_unrecognized_tool(self):
        for name in ('container', 'container.open_image', 'container.write_stdin', 'python'):
            doc = container_document();doc['messages'][3]['author']['name'] = name
            self.assertIsNone(select(doc))
        for key, value in (('is_complete', False), ('error', 'failure'), ('interrupted', True)):
            doc = container_document();doc['messages'][3]['metadata'][key] = value
            self.assertIsNone(select(doc))
        doc = container_document();doc['messages'][3]['status'] = 'in_progress'
        self.assertIsNone(select(doc))

    def test_rejects_new_tool_work_or_nonempty_final(self):
        for later in (
            message('later-call', 'assistant', {'content_type': 'code', 'text': 'work()'}, recipient='container.exec'),
            message('later-tool', 'tool', {'content_type': 'execution_output', 'text': OUTPUT_PATH},
                    author={'role': 'tool', 'name': 'container.exec'}),
        ):
            doc = container_document();doc['messages'].insert(-1, later)
            self.assertIsNone(select(doc))
        doc = container_document();doc['messages'][-1]['content']['parts'] = ['Working']
        self.assertIsNone(select(doc))
        doc = container_document();doc['messages'][-1]['end_turn'] = False
        self.assertIsNone(select(doc))

    def test_never_uses_code_paths_as_output_fallback(self):
        # 代码可包含任意路径；无可靠执行输出时不能从代码挑选产物。
        for output in ('', 'Done', 'None', '/mnt/data/a.png\n/mnt/data/b.png'):
            doc = container_document(output)
            doc['messages'][2]['content']['text'] += "\nprint('/mnt/data/tempting-final.png')"
            self.assertIsNone(select(doc))
        doc = container_document()
        del doc['messages'][3]['content']['text']
        self.assertIsNone(select(doc))

    def test_requires_preceding_generated_image_and_original_user_turn(self):
        doc = container_document();del doc['messages'][1]
        self.assertIsNone(select(doc))
        doc = container_document();doc['messages'][1]['content']['parts'][0]['asset_pointer'] = 'sediment://file-input'
        self.assertIsNone(select(doc))
        doc = container_document()
        doc['messages'].insert(2, message('new-user', 'user', {'content_type': 'text', 'parts': ['later']}))
        self.assertIsNone(select(doc))

    def test_observed_stream_tool_ids_and_calls_still_bind_recovery(self):
        doc = container_document()
        self.assertIsNone(select(doc, required_tool_message_ids=['missing-result']))
        self.assertIsNone(select(doc, required_tool_calls={'container-call': 'python'}))
        self.assertIsNone(select(doc, expected_final_message_id='different-final'))
        self.assertIsNone(select(doc, expected_image_message_id='different-image'))


class ContainerTerminalPipelineTests(unittest.TestCase):
    def backend(self, document):
        import io
        import json
        from unittest.mock import Mock
        from PIL import Image

        image_bytes = io.BytesIO()
        Image.new('RGB', (8, 6), 'blue').save(image_bytes, format='PNG')
        png = image_bytes.getvalue()
        backend = Mock()
        backend._image_submitted_message_id = 'user-1'
        backend.access_token = 'synthetic-container-pipeline'
        backend.stream_conversation.return_value = iter([
            *(json.dumps({'conversation_id': CONVERSATION_ID, 'message': item})
              for item in document['messages']), '[DONE]'])
        backend._get_conversation.return_value = document
        backend.download_final_sandbox_images.return_value = [png]
        return backend, png

    def run_pipeline(self, backend):
        from unittest.mock import patch
        from services.protocol.conversation import ConversationRequest, stream_image_outputs

        # 隔离账号记录、日志和后台清理；只有消息解析与结果格式化运行真实实现。
        with patch('services.protocol.conversation.account_service'), \
             patch('services.protocol.conversation._remove_image_conversation_later'), \
             patch('services.protocol.conversation.logger'):
            return list(stream_image_outputs(backend, ConversationRequest(
                model='gpt-image-2', prompt='synthetic container edit', images=['synthetic input'],
                response_format='b64_json', image_transport='conversation')))

    def test_unique_container_output_returns_png_using_tool_message_id(self):
        import base64

        doc = container_document()
        doc['async_status'] = 4
        backend, png = self.backend(doc)
        results = [item for item in self.run_pipeline(backend) if item.kind == 'result']
        self.assertEqual(1, len(results))
        self.assertEqual(png, base64.b64decode(results[0].data[0]['b64_json']))
        self.assertEqual('container_terminal', results[0].execution['result_source'])
        backend.download_final_sandbox_images.assert_called_once_with(
            CONVERSATION_ID, 'container-result', [OUTPUT_PATH])
        backend._get_conversation.assert_called_once_with(CONVERSATION_ID, timeout_secs=3.0)
        backend._resolve_image_urls.assert_not_called()
        backend.resolve_conversation_image_urls.assert_not_called()
        backend.download_image_bytes.assert_not_called()

    def test_ambiguous_container_output_never_downloads_any_image(self):
        from services.protocol.conversation import ImageGenerationError

        doc = container_document('/mnt/data/a.png\n/mnt/data/b.png')
        doc['async_status'] = 4
        backend, _ = self.backend(doc)
        with self.assertRaises(ImageGenerationError):
            self.run_pipeline(backend)
        backend._get_conversation.assert_called_once_with(CONVERSATION_ID, timeout_secs=3.0)
        backend.download_final_sandbox_images.assert_not_called()
        backend._resolve_image_urls.assert_not_called()
        backend.resolve_conversation_image_urls.assert_not_called()
        backend.download_image_bytes.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
