export async function zipContent(file, maxKiB) {
  if (!file?.size || file.size > maxKiB * 1024) {
    throw new Error(`请选择不超过 ${maxKiB === 4096 ? '4 MiB' : maxKiB + ' KiB'} 的非空 ZIP 文件。`)
  }
  const bytes = new Uint8Array(await file.arrayBuffer())
  let raw = ''
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    raw += String.fromCharCode(...bytes.subarray(offset, offset + 8192))
  }
  return btoa(raw)
}
