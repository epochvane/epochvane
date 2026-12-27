import assert from "node:assert/strict";
import { test } from "node:test";
import type { ProviderContent } from "@getpaseo/plugin/server/provider";
import { imagesOf, refusedImages } from "../server/images";

function image(mimeType: string, data = "aGk="): ProviderContent {
  return { type: "image", data, mimeType };
}

function base64OfSize(bytes: number): string {
  return Buffer.alloc(bytes).toString("base64");
}

test("image parts are named by position among images, with an extension from the type", () => {
  assert.deepEqual(
    imagesOf([
      { type: "text", text: "look at this" },
      image("image/png", "cG5n"),
      { type: "text", text: "and this" },
      image("image/jpeg", "anBn"),
      image("image/webp", "d2Vi"),
      image("image/gif", "Z2lm"),
      image("image/svg+xml", "c3Zn"),
    ]),
    [
      { name: "image-1.png", mimeType: "image/png", data: "cG5n" },
      { name: "image-2.jpg", mimeType: "image/jpeg", data: "anBn" },
      { name: "image-3.webp", mimeType: "image/webp", data: "d2Vi" },
      { name: "image-4.gif", mimeType: "image/gif", data: "Z2lm" },
      { name: "image-5", mimeType: "image/svg+xml", data: "c3Zn" },
    ],
  );
});

test("text-only content gives an empty list", () => {
  assert.deepEqual(imagesOf([{ type: "text", text: "hello" }]), []);
  assert.deepEqual(imagesOf([]), []);
});

test("more than 8 images are refused", () => {
  const images = imagesOf(Array.from({ length: 9 }, () => image("image/png")));
  assert.equal(refusedImages(images), "A message can carry at most 8 images; this one has 9.");
});

test("an unsupported type is refused", () => {
  assert.equal(
    refusedImages(imagesOf([image("image/svg+xml")])),
    "image-1 is image/svg+xml; only PNG, JPEG, WebP and GIF images can be attached.",
  );
});

test("the first unsupported image is reported", () => {
  assert.equal(
    refusedImages(imagesOf([image("image/png"), image("image/bmp"), image("image/svg+xml")])),
    "image-2 is image/bmp; only PNG, JPEG, WebP and GIF images can be attached.",
  );
});

test("an image over 10 MB is refused, with its decoded size", () => {
  assert.equal(
    refusedImages(imagesOf([image("image/png", base64OfSize(11 * 1024 * 1024))])),
    "image-1.png is 11.0 MB; an image can be at most 10 MB.",
  );
});

test("an image of exactly 10 MB is accepted", () => {
  assert.equal(refusedImages(imagesOf([image("image/png", base64OfSize(10 * 1024 * 1024))])), undefined);
});

test("supported images within the limits are accepted", () => {
  assert.equal(
    refusedImages(imagesOf([image("image/png"), image("image/jpeg"), image("image/gif")])),
    undefined,
  );
  assert.equal(refusedImages([]), undefined);
});
