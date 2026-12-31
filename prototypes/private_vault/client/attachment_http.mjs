import { recipientFingerprint } from "./envelope.mjs";
import { readAttachment } from "./read_attachment.mjs";
import { TimelineAccessLost } from "./timeline_page.mjs";
import { readHpkeThumbnail, sealHpkeThumbnail, THUMBNAIL_BYTES, THUMBNAIL_FORMAT } from "./hpke_vault.mjs";

export const ATTACHMENT_PATH = "/api/private-vault/v2/attachment";
const protocol = "threaddock.private-vault.attachment-stream.v1";
const mediaBytes = 32 * 1024 ** 2;
const blockBytes = 64 * 1024;
const playable = new Set([
    "audio/mp4",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/webm",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "video/mp4",
    "video/webm",
]);

export const livePhotoType = "application/vnd.threaddock.live-photo";

export function playableAttachmentKind(type) {
    if (type === livePhotoType) return "video";
    return playable.has(type) ? type.slice(0, type.indexOf("/")) : null;
}

function blocks(stream) {
    return stream.pipeThrough(
        new TransformStream({
            transform(part, controller) {
                for (
                    let offset = 0;
                    offset < part.byteLength;
                    offset += blockBytes
                ) {
                    controller.enqueue(
                        part.subarray(offset, offset + blockBytes),
                    );
                }
            },
        }),
    );
}

// The caller renders the returned Blob locally and revokes its object URL on close.
// A valid prefix, a partial transfer, or a stale request never returns a Blob.
export async function openPrivateAttachment({
    ownerId,
    identity,
    parentRef,
    attachmentRef,
    disposition,
    session,
    signal,
}) {
    let response;
    const chunks = [];
    try {
        signal?.throwIfAborted();
        if (
            attachmentRef.recipient_fingerprint !==
                await recipientFingerprint(identity)
        ) throw new Error();
        response = await fetch(ATTACHMENT_PATH, {
            method: "POST",
            credentials: "omit",
            cache: "no-store",
            redirect: "error",
            headers: {
                Authorization: "Bearer " + session.token,
                "X-CSRF-Token": session.csrf,
                "Content-Type": "application/json",
            },
            body: JSON.stringify({
                protocol,
                init_data: session.init_data,
                parent_ref: parentRef,
                attachment_ref: attachmentRef,
            }),
            signal,
        });
        if (response.status === 401 || response.status === 423) {
            throw new TimelineAccessLost();
        }
        const length = response.headers.get("Content-Length");
        const encoding = response.headers.get("Content-Encoding");
        if (
            response.status !== 200 || !response.body ||
            !/^[1-9][0-9]{0,7}$/.test(length ?? "") ||
            Number(length) > mediaBytes ||
            (encoding && encoding !== "identity") ||
            response.headers.get("Content-Type") !== "application/octet-stream"
        ) throw new Error();
        const media = await readAttachment({
            identity,
            ciphertext: blocks(response.body),
            ciphertextSize: Number(length),
            expected: attachmentRef,
            ownerId,
            parentId: parentRef.record_id,
            maxBytes: mediaBytes,
            staging: new WritableStream({
                write(chunk) {
                    signal?.throwIfAborted();
                    chunks.push(chunk.slice());
                },
            }),
        });
        signal?.throwIfAborted();
        if (
            media.ephemeral !== (disposition?.ephemeral ?? false) ||
            media.protected !== (disposition?.protected ?? false) ||
            !playableAttachmentKind(media.mime_type)
        ) throw new Error();
        return new Blob(chunks, { type: media.mime_type });
    } catch (error) {
        if (response?.body && !response.body.locked) {
            await response.body.cancel().catch(() => {});
        }
        if (error instanceof TimelineAccessLost) throw error;
        throw new Error("Cannot open private vault attachment");
    } finally {
        for (const chunk of chunks) chunk.fill(0);
    }
}

export async function openPrivateThumbnail({ ownerId, keyPair, parentRef, attachmentRef, session, signal }) {
    const response = await fetch("/api/private-vault/v2/attachments/thumbnail", {
        method: "POST", credentials: "omit", cache: "no-store", redirect: "error", signal,
        headers: { Authorization: "Bearer " + session.token, "X-CSRF-Token": session.csrf, "Content-Type": "application/json" },
        body: JSON.stringify({ protocol: THUMBNAIL_FORMAT, init_data: session.init_data, parent_ref: parentRef, attachment_ref: attachmentRef }),
    });
    if (response.status === 401 || response.status === 423) throw new TimelineAccessLost();
    if (response.status === 204) { await response.body?.cancel(); return null; }
    const length = response.headers.get("Content-Length");
    if (response.status !== 200 || !response.body || Number(length) > THUMBNAIL_BYTES ||
        response.headers.get("Content-Type") !== "application/octet-stream") {
        await response.body?.cancel().catch(() => {});
        throw new Error("Cannot open private vault thumbnail");
    }
    const reader = response.body.getReader(), data = new Uint8Array(THUMBNAIL_BYTES);
    let used = 0;
    try {
        for (;;) {
            signal?.throwIfAborted();
            const part = await reader.read();
            if (part.done) break;
            if (used + part.value.length > data.length) throw new Error();
            data.set(part.value, used);
            used += part.value.length;
        }
        if (length !== null && Number(length) !== used) throw new Error();
        return await readHpkeThumbnail({ keyPair, ciphertext: data.subarray(0, used), parentRef, attachmentRef, ownerId });
    } catch (error) {
        await reader.cancel().catch(() => {});
        throw error;
    } finally { reader.releaseLock(); data.fill(0); }
}

export async function preparePrivateThumbnail({ ownerId, keyPair, parentRef, attachmentRef, session, file, signal }) {
    signal?.throwIfAborted();
    const ciphertext = await sealHpkeThumbnail({ ownerId, keyPair, parentRef, attachmentRef, file });
    try {
        signal?.throwIfAborted();
        const response = await fetch("/api/private-vault/v2/attachments/thumbnail/prepare", {
            method: "POST", credentials: "omit", cache: "no-store", redirect: "error", signal,
            headers: { Authorization: "Bearer " + session.token, "X-CSRF-Token": session.csrf, "Content-Type": "application/json" },
            body: JSON.stringify({ protocol: THUMBNAIL_FORMAT, init_data: session.init_data,
                parent_ref: parentRef, attachment_ref: attachmentRef, ciphertext: btoa(String.fromCharCode(...ciphertext)) }),
        });
        await response.body?.cancel().catch(() => {});
        if (response.status === 401 || response.status === 423) throw new TimelineAccessLost();
        return response.status === 204;
    } finally { ciphertext.fill(0); }
}
