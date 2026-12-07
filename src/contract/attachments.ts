import { z } from "zod";

/** The pictures an ask can carry. SVG is left out: it can hold script. */
export const ATTACHMENT_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"] as const;
type AttachmentType = (typeof ATTACHMENT_TYPES)[number];

/** One picture's bytes. Its base64 form, with the rest of the upload body, stays under the 4 MiB request limit. */
export const MAX_ATTACHMENT_BYTES = 3_000_000;
/** Pictures per issue. */
export const MAX_ATTACHMENTS = 8;
export const MAX_ATTACHMENT_NAME = 200;

/** `POST /api/issues/:issue/attachments`: one picture, its bytes as standard base64. */
export const attachmentCreate = z.strictObject({
  name: z.string().trim().min(1).max(MAX_ATTACHMENT_NAME),
  contentType: z.enum(ATTACHMENT_TYPES),
  data: z.string().min(1).max(Math.ceil(MAX_ATTACHMENT_BYTES / 3) * 4),
});
export type AttachmentCreate = z.infer<typeof attachmentCreate>;

/** A picture as listed: everything but its bytes, which `GET /api/attachments/:id` serves. */
export const attachment = z.strictObject({
  id: z.string().min(1),
  issueId: z.string().min(1),
  name: z.string().min(1),
  contentType: z.enum(ATTACHMENT_TYPES),
  size: z.number().int().min(1).max(MAX_ATTACHMENT_BYTES),
  createdAt: z.iso.datetime(),
});
export type Attachment = z.infer<typeof attachment>;

/** The type a picture's first bytes say it is, or null for anything else. The stored type must be what the bytes are, not what the upload claimed. */
export function sniffImage(bytes: Uint8Array): AttachmentType | null {
  const starts = (...signature: number[]) => signature.every((byte, at) => bytes[at] === byte);
  if (starts(0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a)) return "image/png";
  if (starts(0xff, 0xd8, 0xff)) return "image/jpeg";
  if (starts(0x47, 0x49, 0x46, 0x38) && (bytes[4] === 0x37 || bytes[4] === 0x39) && bytes[5] === 0x61) return "image/gif";
  // RIFF....WEBP
  if (starts(0x52, 0x49, 0x46, 0x46) && bytes[8] === 0x57 && bytes[9] === 0x45 && bytes[10] === 0x42 && bytes[11] === 0x50) return "image/webp";
  return null;
}
