"""One-page, non-persistent OCR comparisons for the teacher review screen."""

import base64

import requests


OCR_PROMPT = (
    '이 사진에 실제로 보이는 한국어 손글씨와 인쇄 글자를 위에서 아래로 그대로 옮겨 적으세요. '
    '문장, 맞춤법, 단어를 추측하여 고치거나 내용을 요약하지 마세요. '
    '읽을 수 없는 부분은 [판독 불가]로 표시하고 원래 줄바꿈과 번호를 최대한 유지하세요. '
    '전사한 텍스트만 출력하세요.'
)

MODELS = {
    'gemini-2.5-flash-lite': {'provider': 'gemini', 'input_usd_per_million': 0.10, 'output_usd_per_million': 0.40},
    'gpt-4.1-nano': {'provider': 'openai', 'input_usd_per_million': 0.10, 'output_usd_per_million': 0.40},
}


def compare_notebook_image(image_data, model, api_key):
    """Return the transcription and billed tokens; never writes to the database."""
    if model not in MODELS:
        raise ValueError('지원하지 않는 비교 모델입니다.')
    encoded = base64.b64encode(image_data).decode('ascii')
    if model.startswith('gemini-'):
        response = requests.post(
            f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent',
            headers={'x-goog-api-key': api_key},
            json={
                'contents': [{'parts': [
                    {'text': OCR_PROMPT},
                    {'inline_data': {'mime_type': 'image/jpeg', 'data': encoded}},
                ]}],
                'generationConfig': {'temperature': 0, 'maxOutputTokens': 3000},
            },
            timeout=120,
        )
        response.raise_for_status()
        payload = response.json()
        text = '\n'.join(
            part.get('text', '')
            for candidate in payload.get('candidates', [])
            for part in candidate.get('content', {}).get('parts', [])
            if part.get('text')
        ).strip()
        usage = payload.get('usageMetadata') or {}
        input_tokens = usage.get('promptTokenCount', 0)
        output_tokens = usage.get('candidatesTokenCount', 0)
    else:
        response = requests.post(
            'https://api.openai.com/v1/chat/completions',
            headers={'Authorization': f'Bearer {api_key}'},
            json={
                'model': model,
                'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': OCR_PROMPT},
                    {'type': 'image_url', 'image_url': {
                        'url': f'data:image/jpeg;base64,{encoded}', 'detail': 'high',
                    }},
                ]}],
                'temperature': 0,
                'max_tokens': 3000,
            },
            timeout=120,
        )
        response.raise_for_status()
        payload = response.json()
        text = (payload.get('choices') or [{}])[0].get('message', {}).get('content', '').strip()
        usage = payload.get('usage') or {}
        input_tokens = usage.get('prompt_tokens', 0)
        output_tokens = usage.get('completion_tokens', 0)
    if not text:
        raise RuntimeError('모델이 읽을 수 있는 텍스트를 반환하지 않았습니다.')
    rates = MODELS[model]
    cost = (input_tokens * rates['input_usd_per_million'] + output_tokens * rates['output_usd_per_million']) / 1_000_000
    return {'text': text[:100_000], 'model': model, 'input_tokens': input_tokens,
            'output_tokens': output_tokens, 'estimated_cost_usd': round(cost, 6)}
