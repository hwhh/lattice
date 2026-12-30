import { ATTACHMENT_TYPES, MAX_ATTACHMENTS, MAX_ATTACHMENT_BYTES, MAX_ATTACHMENT_NAME, sniffImage, type AttachmentCreate } from "@/contract/attachments";

/** The longest side a picture is redrawn at when it has to be made smaller. */
const MAX_SIDE = 2400;
const JPEG_QUALITY = 0.85;

/** The `accept` of the file input: the types stored as they are. Anything else the browser can draw is redrawn as JPEG. */
export const PICTURE_ACCEPT = ATTACHMENT_TYPES.join(",");

const named = (files: File[]) => files.map((file) => file.name).join(", ");

/** The pictures of `files` an ask with `room` left takes, and what to tell the owner about the rest, or null when it takes all. */
export function takePictures(files: Iterable<File>, room: number): { taken: File[]; left: string | null } {
  const all = [...files];
  const pictures = all.filter((file) => file.type.startsWith("image/"));
  const taken = pictures.slice(0, Math.max(0, room));
  const others = all.filter((file) => !pictures.includes(file)), over = pictures.slice(taken.length);
  const left = [
    others.length > 0 && `Not attached, not a picture: ${named(others)}.`,
    over.length > 0 && `Not attached, an ask holds ${MAX_ATTACHMENTS} pictures: ${named(over)}.`,
  ].filter(Boolean).join(" ");
  return { taken, left: left || null };
}

function base64(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("The picture could not be read"));
    reader.onload = () => resolve(String(reader.result).slice(String(reader.result).indexOf(",") + 1));
    reader.readAsDataURL(blob);
  });
}

/** Redraws a picture as JPEG, no side longer than `side`. */
async function redraw(file: Blob, side: number): Promise<Blob> {
  const bitmap = await createImageBitmap(file).catch(() => {
    throw new Error("This file is not a picture the browser can read");
  });
  const scale = Math.min(1, side / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(bitmap.width * scale));
  canvas.height = Math.max(1, Math.round(bitmap.height * scale));
  const context = canvas.getContext("2d");
  if (!context) throw new Error("The picture could not be resized");
  // JPEG has no transparency: a transparent screenshot is drawn on white, not black.
  context.fillStyle = "#fff";
  context.fillRect(0, 0, canvas.width, canvas.height);
  context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  bitmap.close();
  return new Promise((resolve, reject) => canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("The picture could not be resized"))), "image/jpeg", JPEG_QUALITY));
}

/**
 * A picture as the upload body. One of the stored types that fits is sent as it is, under the type its bytes say it is:
 * the server checks the bytes, and a file's own type is only the browser's guess from its name. A larger one, or
 * another type the browser can draw, is redrawn as JPEG, smaller each time until it fits; one that still does not fit
 * is refused.
 */
export async function pictureUpload(file: File): Promise<AttachmentCreate> {
  const original = file.name.trim() || "picture";
  const name = [...original].slice(0, MAX_ATTACHMENT_NAME).join("");
  // A redrawn picture is a JPEG whatever it was: the name is cut after the new extension is counted, so it still fits.
  const redrawn = `${[...original.replace(/\.[A-Za-z0-9]+$/, "")].slice(0, MAX_ATTACHMENT_NAME - 4).join("")}.jpg`;
  const contentType = sniffImage(new Uint8Array(await file.slice(0, 12).arrayBuffer()));
  if (contentType && file.size <= MAX_ATTACHMENT_BYTES) return { name, contentType, data: await base64(file) };
  for (let side = MAX_SIDE; side >= 600; side = Math.round(side * 0.7)) {
    const smaller = await redraw(file, side);
    if (smaller.size <= MAX_ATTACHMENT_BYTES) return { name: redrawn, contentType: "image/jpeg", data: await base64(smaller) };
  }
  throw new Error(`${name} is too large to attach`);
}
