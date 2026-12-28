export async function zipContent(file) {
  if (!file?.size || file.size > 4 * 1024 * 1024) {
    throw new Error('请选择不超过 4 MiB 的非空 ZIP 文件。')
  }
  const bytes = new Uint8Array(await file.arrayBuffer())
  let raw = ''
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    raw += String.fromCharCode(...bytes.subarray(offset, offset + 8192))
  }
  return btoa(raw)
}
