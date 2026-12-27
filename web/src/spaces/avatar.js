const side = 96

export async function avatarPixels(file) {
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = side
  const ctx = canvas.getContext('2d')
  if (file) {
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type) || file.size > 5 * 1024 * 1024) {
      throw new Error('请选择不超过 5 MB 的 PNG、JPEG 或 WebP 图片。')
    }
    const image = await createImageBitmap(file).catch(() => null)
    if (!image) throw new Error('无法读取图片，请换一张。')
    const size = Math.min(image.width, image.height)
    ctx.drawImage(image, (image.width - size) / 2, (image.height - size) / 2, size, size, 0, 0, side, side)
    image.close()
  } else {
    const hue = Math.floor(Math.random() * 360)
    ctx.fillStyle = 'hsl(' + hue + ' 60% 92%)'
    ctx.fillRect(0, 0, side, side)
    ctx.fillStyle = 'hsl(' + hue + ' 56% 38%)'
    for (let y = 0; y < 5; y++) {
      for (let x = 0; x < 3; x++) {
        if (Math.random() > 0.5 || (x === 2 && y === 2)) {
          ctx.fillRect(18 + x * 12, 18 + y * 12, 12, 12)
          ctx.fillRect(66 - x * 12, 18 + y * 12, 12, 12)
        }
      }
    }
  }
  return btoa(String.fromCharCode(...ctx.getImageData(0, 0, side, side).data))
}
