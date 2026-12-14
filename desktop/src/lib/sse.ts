import { ApiError, buildMutatingHeaders } from './api';

export interface SseFrame {
  id?: string;
  event: string;
  data: unknown;
  rawData: string;
}

export async function consumeSseStream(
  url: string,
  options: {
    method?: 'GET' | 'POST';
    body?: unknown;
    headers?: Record<string, string>;
    signal?: AbortSignal;
    onFrame: (frame: SseFrame) => void;
  },
): Promise<void> {
  const method = options.method ?? 'GET';
  const headers: Record<string, string> =
    method === 'POST'
      ? buildMutatingHeaders({
          Accept: 'text/event-stream',
          'Content-Type': 'application/json',
          ...options.headers,
        })
      : {
          Accept: 'text/event-stream',
          ...options.headers,
        };

  const res = await fetch(url, {
    method,
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    credentials: 'same-origin',
    signal: options.signal,
  });

  if (!res.ok) {
    let code = `HTTP_${res.status}`;
    let message = res.statusText || `流式请求失败 (${res.status})`;
    try {
      const json = await res.json();
      if (json?.error) {
        code = json.error.code || code;
        message = json.error.message || message;
      } else if (typeof json?.detail === 'string') {
        message = json.detail;
      }
    } catch {
      // ignore
    }
    throw new ApiError(res.status, code, message);
  }

  if (!res.body) {
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const dispatchBlock = (block: string) => {
    const lines = block.split(/\r?\n/);
    let eventName = 'message';
    let eventId: string | undefined;
    const dataLines: string[] = [];

    for (const line of lines) {
      if (!line || line.startsWith(':')) {
        continue;
      }
      const colonIdx = line.indexOf(':');
      const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
      const rawValue =
        colonIdx === -1
          ? ''
          : line[colonIdx + 1] === ' '
            ? line.slice(colonIdx + 2)
            : line.slice(colonIdx + 1);

      if (field === 'event') {
        eventName = rawValue.trim() || 'message';
      } else if (field === 'id') {
        eventId = rawValue.trim();
      } else if (field === 'data') {
        dataLines.push(rawValue);
      }
    }

    if (dataLines.length === 0) {
      return;
    }

    const rawData = dataLines.join('\n');
    let parsed: unknown = rawData;
    try {
      parsed = JSON.parse(rawData);
    } catch {
      // Preserve plain text if non-JSON
    }

    options.onFrame({
      id: eventId,
      event: eventName,
      data: parsed,
      rawData,
    });
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let boundaryMatch: RegExpExecArray | null;
      const sepRegex = /\r?\n\r?\n/;
      while ((boundaryMatch = sepRegex.exec(buffer)) !== null) {
        const chunk = buffer.slice(0, boundaryMatch.index);
        buffer = buffer.slice(boundaryMatch.index + boundaryMatch[0].length);
        if (chunk.trim()) {
          dispatchBlock(chunk);
        }
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) {
      dispatchBlock(buffer);
    }
  } finally {
    reader.releaseLock();
  }
}
