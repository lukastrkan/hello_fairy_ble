/** Compact zero-dependency GIF87a/89a frame decoder for Curtain Studio. */
const MAX_GIF_PIXELS = 32_000_000;
const MAX_GIF_FRAMES = 300;

function lzwDecode(minCodeSize, compressed, expectedPixels) {
  if (minCodeSize < 2 || minCodeSize > 8) {
    throw new Error("Invalid GIF LZW code size.");
  }
  const clearCode = 1 << minCodeSize;
  const eoiCode = clearCode + 1;
  let codeSize = minCodeSize + 1;
  let nextCode = eoiCode + 1;
  let maxCode = 1 << codeSize;

  const prefix = new Int32Array(4096).fill(-1);
  const suffix = new Uint8Array(4096);
  const stack = new Uint8Array(4096);
  for (let i = 0; i < clearCode; i++) suffix[i] = i;

  const out = new Uint8Array(expectedPixels);
  let outPos = 0;
  let bitBuf = 0;
  let bitCount = 0;
  let pos = 0;
  let prevCode = -1;
  let firstChar = 0;

  while (outPos < expectedPixels) {
    while (bitCount < codeSize) {
      if (pos >= compressed.length) return out;
      bitBuf |= compressed[pos++] << bitCount;
      bitCount += 8;
    }
    let code = bitBuf & ((1 << codeSize) - 1);
    bitBuf >>= codeSize;
    bitCount -= codeSize;

    if (code === clearCode) {
      codeSize = minCodeSize + 1;
      nextCode = eoiCode + 1;
      maxCode = 1 << codeSize;
      prevCode = -1;
      continue;
    }
    if (code === eoiCode) break;

    if (prevCode === -1) {
      if (code >= clearCode) throw new Error("Corrupt GIF stream.");
      out[outPos++] = suffix[code];
      prevCode = code;
      firstChar = code;
      continue;
    }

    const inCode = code;
    let stackTop = 0;
    if (code >= nextCode) {
      if (code > nextCode) throw new Error("Corrupt GIF LZW code.");
      stack[stackTop++] = firstChar;
      code = prevCode;
    }
    while (code >= clearCode) {
      if (stackTop >= 4096) throw new Error("Corrupt GIF LZW table.");
      stack[stackTop++] = suffix[code];
      code = prefix[code];
    }
    firstChar = suffix[code];
    stack[stackTop++] = firstChar;
    while (stackTop > 0 && outPos < expectedPixels) {
      out[outPos++] = stack[--stackTop];
    }

    if (nextCode < 4096) {
      prefix[nextCode] = prevCode;
      suffix[nextCode] = firstChar;
      nextCode++;
      if (nextCode >= maxCode && codeSize < 12) {
        codeSize++;
        maxCode = 1 << codeSize;
      }
    }
    prevCode = inCode;
  }
  return out;
}

export function isGifBytes(bytes) {
  if (!bytes || bytes.length < 6) return false;
  return (
    bytes[0] === 0x47 &&
    bytes[1] === 0x49 &&
    bytes[2] === 0x46 &&
    bytes[3] === 0x38 &&
    (bytes[4] === 0x37 || bytes[4] === 0x39) &&
    bytes[5] === 0x61
  );
}

export function decodeGifFrames(buffer) {
  const data = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  if (data.length < 13 || !isGifBytes(data)) {
    throw new Error("Not a valid GIF file.");
  }
  const width = data[6] | (data[7] << 8);
  const height = data[8] | (data[9] << 8);
  const packed = data[10];
  if (width <= 0 || height <= 0) throw new Error("Invalid GIF dimensions.");
  if (width * height > MAX_GIF_PIXELS) {
    throw new Error("Choose an image below 32 megapixels.");
  }

  let pos = 13;
  let gct = null;
  if (packed & 0x80) {
    const gctSize = 3 * (1 << ((packed & 0x07) + 1));
    if (pos + gctSize > data.length) throw new Error("Truncated GIF palette.");
    gct = data.subarray(pos, pos + gctSize);
    pos += gctSize;
  }

  let canvas = new Uint8ClampedArray(width * height * 4);
  const frames = [];
  let disposal = 0;
  let transparentIdx = -1;

  const skipSubblocks = () => {
    while (pos < data.length) {
      const len = data[pos++];
      if (len === 0) return;
      pos += len;
    }
  };

  while (pos < data.length) {
    const intro = data[pos++];
    if (intro === 0x3b) break;
    if (intro === 0x21) {
      if (pos >= data.length) break;
      const label = data[pos++];
      if (label === 0xf9 && pos + 5 <= data.length && data[pos] === 4) {
        const gcePacked = data[pos + 1];
        disposal = (gcePacked >> 2) & 0x07;
        transparentIdx = gcePacked & 0x01 ? data[pos + 4] : -1;
        pos += 5;
        if (pos < data.length && data[pos] === 0) pos++;
      } else {
        skipSubblocks();
      }
      continue;
    }
    if (intro !== 0x2c) continue;
    if (pos + 9 > data.length) throw new Error("Truncated GIF frame.");
    const left = data[pos] | (data[pos + 1] << 8);
    const top = data[pos + 2] | (data[pos + 3] << 8);
    const fw = data[pos + 4] | (data[pos + 5] << 8);
    const fh = data[pos + 6] | (data[pos + 7] << 8);
    const imgPacked = data[pos + 8];
    pos += 9;

    const interlaced = Boolean(imgPacked & 0x40);
    let table = gct;
    if (imgPacked & 0x80) {
      const lctSize = 3 * (1 << ((imgPacked & 0x07) + 1));
      if (pos + lctSize > data.length) {
        throw new Error("Truncated GIF local palette.");
      }
      table = data.subarray(pos, pos + lctSize);
      pos += lctSize;
    }
    if (!table) throw new Error("GIF frame has no color table.");
    if (pos >= data.length) throw new Error("Truncated GIF image data.");
    const minCodeSize = data[pos++];

    const subblocks = [];
    let totalLen = 0;
    while (pos < data.length) {
      const blockLen = data[pos++];
      if (blockLen === 0) break;
      if (pos + blockLen > data.length) {
        throw new Error("Truncated GIF LZW block.");
      }
      subblocks.push(data.subarray(pos, pos + blockLen));
      totalLen += blockLen;
      pos += blockLen;
    }
    const compressed = new Uint8Array(totalLen);
    let writePos = 0;
    for (const block of subblocks) {
      compressed.set(block, writePos);
      writePos += block.length;
    }

    const indices = lzwDecode(minCodeSize, compressed, fw * fh);
    const previous = disposal === 3 ? canvas.slice() : null;

    const rowOrder = [];
    if (interlaced) {
      for (const [start, step] of [
        [0, 8],
        [4, 8],
        [2, 4],
        [1, 2],
      ]) {
        for (let r = start; r < fh; r += step) rowOrder.push(r);
      }
    } else {
      for (let r = 0; r < fh; r++) rowOrder.push(r);
    }

    const paletteCount = table.length / 3;
    for (let srcRow = 0; srcRow < rowOrder.length; srcRow++) {
      const cy = top + rowOrder[srcRow];
      if (cy < 0 || cy >= height) continue;
      const rowBase = srcRow * fw;
      for (let fx = 0; fx < fw; fx++) {
        const cx = left + fx;
        if (cx < 0 || cx >= width) continue;
        const idxPos = rowBase + fx;
        if (idxPos >= indices.length) continue;
        const colorIdx = indices[idxPos];
        if (colorIdx === transparentIdx || colorIdx >= paletteCount) continue;
        const off = (cy * width + cx) * 4;
        canvas[off] = table[colorIdx * 3];
        canvas[off + 1] = table[colorIdx * 3 + 1];
        canvas[off + 2] = table[colorIdx * 3 + 2];
        canvas[off + 3] = 255;
      }
    }

    frames.push(canvas.slice());
    if (frames.length >= MAX_GIF_FRAMES) break;

    if (disposal === 2) {
      for (let fy = 0; fy < fh; fy++) {
        const cy = top + fy;
        if (cy < 0 || cy >= height) continue;
        for (let fx = 0; fx < fw; fx++) {
          const cx = left + fx;
          if (cx >= 0 && cx < width) {
            const off = (cy * width + cx) * 4;
            canvas[off] = 0;
            canvas[off + 1] = 0;
            canvas[off + 2] = 0;
            canvas[off + 3] = 0;
          }
        }
      }
    } else if (disposal === 3 && previous) {
      canvas = previous;
    }

    disposal = 0;
    transparentIdx = -1;
  }

  if (!frames.length) throw new Error("GIF contains no image frames.");
  return { width, height, frames };
}
