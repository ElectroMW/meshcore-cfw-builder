// Adafruit serial application DFU transport adapted from MeshCore Web Flasher.
// https://github.com/meshcore-dev/flasher.meshcore.io/blob/45a5257/lib/dfu.js
// See nrf52-dfu-license.txt.

const SLIP_END = 0xc0;
const SLIP_ESCAPE = 0xdb;
const CHUNK = 512;
const PAGE_SIZE = 4096;
const PAGE_WRITE_MS = 103;
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

function words(...values) {
  const data = new Uint8Array(values.length * 4);
  const view = new DataView(data.buffer);
  values.forEach((value, index) => view.setUint32(index * 4, value, true));
  return data;
}

function crc16(data) {
  let crc = 0xffff;
  for (const byte of data) {
    // The shifts below can leave bits above the 16-bit CRC in this JS number.
    crc = ((crc >>> 8) & 0xff) | ((crc << 8) & 0xff00);
    crc ^= byte;
    crc ^= (crc & 0xff) >> 4;
    crc ^= (crc << 8) << 4;
    crc ^= ((crc & 0xff) << 4) << 1;
  }
  return crc & 0xffff;
}

function encodeFrame(sequence, data) {
  const header = [0xc0 | sequence | (((sequence + 1) % 8) << 3),
                  14 | ((data.length & 15) << 4), data.length >> 4];
  header.push((-header[0] - header[1] - header[2]) & 0xff);
  const body = [...header, ...data];
  const crc = crc16(body);
  body.push(crc & 0xff, crc >> 8);
  const wire = [SLIP_END];
  for (const byte of body) {
    if (byte === SLIP_END || byte === SLIP_ESCAPE) {
      wire.push(SLIP_ESCAPE, byte === SLIP_END ? 0xdc : 0xdd);
    } else {
      wire.push(byte);
    }
  }
  wire.push(SLIP_END);
  return Uint8Array.from(wire);
}

async function readAck(reader, phase) {
  let timer;
  let bytesReceived = 0;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => {
      const detail = bytesReceived === 0
        ? 'The selected port returned no bytes.'
        : `The selected port returned ${bytesReceived} bytes without a valid DFU acknowledgement.`;
      reject(new Error(`USB DFU timed out during ${phase}. ${detail}`));
    }, 5000);
  });
  try {
    let frame = null;
    while (true) {
      const {value, done} = await Promise.race([reader.read(), timeout]);
      if (done) throw new Error(`The USB port closed during ${phase}.`);
      bytesReceived += value.length;
      for (const byte of value) {
        if (byte === SLIP_END) {
          if (frame && frame.length) {
            const header = [];
            for (let i = 0; i < frame.length && header.length < 4; i++) {
              if (frame[i] === SLIP_ESCAPE) {
                const escaped = frame[++i];
                if (escaped !== 0xdc && escaped !== 0xdd) break;
                header.push(escaped === 0xdc ? SLIP_END : SLIP_ESCAPE);
              } else {
                header.push(frame[i]);
              }
            }
            if (header.length === 4 && (header[0] & 0xc7) === 0 &&
                header[1] === 0 && header[2] === 0 && ((header[0] + header[3]) & 0xff) === 0) {
              return (header[0] >> 3) & 7;
            }
          }
          frame = [];
        } else if (frame && frame.length < 16) {
          frame.push(byte);
        }
      }
    }
  } finally {
    clearTimeout(timer);
  }
}

export async function flashNrf52(port, payload, onProgress) {
  const data = new Uint8Array(payload);
  if (data.length < 6) throw new Error("Serial DFU package is incomplete.");
  const appOffset = 4 + new DataView(payload).getUint32(0, true);
  if (appOffset < 5 || appOffset > 516 || appOffset >= data.length) {
    throw new Error("Serial DFU package has an invalid init packet.");
  }
  const init = data.subarray(4, appOffset);
  const image = data.subarray(appOffset);
  await port.open({baudRate: 115200});
  let reader, writer;
  try {
    // Match adafruit-nrfutil's asserted DTR and settling time before sending.
    await port.setSignals({dataTerminalReady: true});
    await delay(100);
    reader = port.readable.getReader();
    writer = port.writable.getWriter();
    let sequence = 0;
    let lastAck = null;
    async function send(frame, phase) {
      sequence = (sequence + 1) % 8;
      await writer.write(encodeFrame(sequence, frame));
      const ack = await readAck(reader, phase);
      if (lastAck !== null && ack !== (lastAck + 1) % 8) {
        throw new Error(`Unexpected DFU acknowledgement during ${phase}.`);
      }
      lastAck = ack;
    }
    await send(words(3, 4, 0, 0, image.length), 'the initial handshake');
    await delay(Math.max(500, (Math.ceil(image.length / PAGE_SIZE) + 1) * 90));
    await send(new Uint8Array([...words(1), ...init, 0, 0]), 'firmware initialization');
    await delay(PAGE_WRITE_MS);
    for (let offset = 0; offset < image.length; offset += CHUNK) {
      const chunk = image.subarray(offset, offset + CHUNK);
      await send(new Uint8Array([...words(4), ...chunk]), `firmware transfer at byte ${offset}`);
      const sent = offset + chunk.length;
      onProgress(Math.min(99, Math.round(sent * 100 / image.length)));
      if (sent % PAGE_SIZE === 0) await delay(PAGE_WRITE_MS);
    }
    await delay(PAGE_WRITE_MS);
    await send(words(5), 'firmware finalization');
    onProgress(100);
  } finally {
    if (reader) {
      try { await reader.cancel(); } catch {}
      reader.releaseLock();
    }
    if (writer) writer.releaseLock();
    try { await port.close(); } catch {}
  }
}
