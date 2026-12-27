import type { ProviderContent } from "@getpaseo/plugin/server/provider";

export interface ImageAttachment {
  name: string;
  mimeType: string;
  data: string;
}

const MAX_IMAGES = 8;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;

const EXTENSIONS: Record<string, string> = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/webp": "webp",
  "image/gif": "gif",
};

export function imagesOf(content: readonly ProviderContent[]): ImageAttachment[] {
  const images: ImageAttachment[] = [];
  for (const part of content) {
    if (part.type !== "image") continue;
    const extension = EXTENSIONS[part.mimeType];
    images.push({
      name: extension ? `image-${images.length + 1}.${extension}` : `image-${images.length + 1}`,
      mimeType: part.mimeType,
      data: part.data,
    });
  }
  return images;
}

export function refusedImages(images: readonly ImageAttachment[]): string | undefined {
  if (images.length > MAX_IMAGES) {
    return `A message can carry at most ${MAX_IMAGES} images; this one has ${images.length}.`;
  }
  for (const image of images) {
    if (!(image.mimeType in EXTENSIONS)) {
      return `${image.name} is ${image.mimeType}; only PNG, JPEG, WebP and GIF images can be attached.`;
    }
    const bytes = decodedSize(image.data);
    if (bytes > MAX_IMAGE_BYTES) {
      return `${image.name} is ${(bytes / (1024 * 1024)).toFixed(1)} MB; an image can be at most 10 MB.`;
    }
  }
  return undefined;
}

function decodedSize(data: string): number {
  let padding = 0;
  while (padding < 2 && data.charCodeAt(data.length - 1 - padding) === 61) padding++;
  return Math.floor((data.length * 3) / 4) - padding;
}
