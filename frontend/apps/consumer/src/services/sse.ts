export interface SseEvent {
  id: string | null;
  event: string;
  data: string;
}

/**
 * Incremental Server-Sent Events decoder.
 *
 * - TextDecoder({stream:true}) handles UTF-8 code points split across chunks.
 * - Events are dispatched only on a blank line, so a half-received `products`
 *   event is never exposed to callers.
 * - Comments and heartbeat lines (`: ...`) are ignored.
 */
export class SseDecoder {
  private readonly decoder = new TextDecoder("utf-8");
  private buffer = "";
  private eventName = "";
  private dataLines: string[] = [];
  private lastEventId: string | null = null;

  push(chunk: Uint8Array): SseEvent[] {
    this.buffer += this.decoder.decode(chunk, { stream: true });
    return this.drain(false);
  }

  /** Flush at EOF. An unterminated final event is intentionally discarded. */
  finish(): SseEvent[] {
    const events = this.drain(true);
    this.buffer = "";
    this.eventName = "";
    this.dataLines = [];
    return events;
  }

  private drain(final: boolean): SseEvent[] {
    const events: SseEvent[] = [];
    let index = 0;
    while (index < this.buffer.length) {
      const lf = this.buffer.indexOf("\n", index);
      const cr = this.buffer.indexOf("\r", index);
      let lineEnd = -1;
      let next = -1;
      if (cr !== -1 && (lf === -1 || cr < lf)) {
        if (cr === this.buffer.length - 1 && !final) {
          break;
        }
        lineEnd = cr;
        next = this.buffer[cr + 1] === "\n" ? cr + 2 : cr + 1;
      } else if (lf !== -1) {
        lineEnd = lf;
        next = lf + 1;
      } else {
        break;
      }
      const line = this.buffer.slice(index, lineEnd);
      index = next;
      const dispatched = this.processLine(line);
      if (dispatched) {
        events.push(dispatched);
      }
    }
    this.buffer = this.buffer.slice(index);
    return events;
  }

  private processLine(line: string): SseEvent | null {
    if (line === "") {
      if (this.dataLines.length === 0) {
        this.eventName = "";
        return null;
      }
      const event: SseEvent = {
        id: this.lastEventId,
        event: this.eventName || "message",
        data: this.dataLines.join("\n"),
      };
      this.eventName = "";
      this.dataLines = [];
      return event;
    }
    if (line.startsWith(":")) {
      return null;
    }
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }
    if (field === "event") {
      this.eventName = value;
    } else if (field === "data") {
      this.dataLines.push(value);
    } else if (field === "id") {
      if (!value.includes("\u0000")) {
        this.lastEventId = value;
      }
    }
    return null;
  }
}

export async function* readSseEvents(
  body: ReadableStream<Uint8Array>,
): AsyncGenerator<SseEvent> {
  const reader = body.getReader();
  const decoder = new SseDecoder();
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        for (const event of decoder.finish()) {
          yield event;
        }
        return;
      }
      if (value) {
        for (const event of decoder.push(value)) {
          yield event;
        }
      }
    }
  } finally {
    reader.releaseLock();
  }
}
