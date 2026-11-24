import React, { useEffect, useState } from 'react';
import { apiJson } from '../lib/api';

// Human names for the ledger's module keys (source_sidecar.MODULE_LABELS).
const MODULE_LABELS = {
  clips: 'clip maker',
  manual_clips: 'chat picks',
  comedy: 'comedy',
  thumbnail: 'thumbnails',
  recap: 'movie recap',
  movie_shorts: 'movie shorts',
  movie_edits: 'movie edits',
};

// What the sidecars beside a local video say: is it transcribed already (so
// the next job skips transcription) and what has been made from it. Advisory:
// any failure renders nothing.
export default function SourceSidecarBadge({ videoPath }) {
  const [info, setInfo] = useState(null);

  useEffect(() => {
    const path = (videoPath || '').trim().replace(/^"|"$/g, '');
    setInfo(null);
    if (!path) return undefined;
    let cancelled = false;
    const t = setTimeout(async () => {
      try {
        const data = await apiJson('/api/source/sidecar', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ video_path: path }),
        });
        if (!cancelled) setInfo(data);
      } catch {
        if (!cancelled) setInfo(null);
      }
    }, 400);
    return () => { cancelled = true; clearTimeout(t); };
  }, [videoPath]);

  if (!info || !info.enabled) return null;
  const t = info.transcript;
  const used = Object.entries(info.by_module || {});
  if (!info.transcribed && !used.length) return null;

  return (
    <div className="rounded-input border border-rule bg-paper3 p-2 space-y-1 text-[12px] text-ink2">
      {info.transcribed && t && (
        <p>
          {t.reusable_now ? '✓ Already transcribed — this job skips transcription' : '⚠ Transcribed before, but not reusable for these settings'}
          <span className="text-ink3"> ({t.language || '?'}, {t.settings?.model || '?'}, {t.created || '?'})</span>
          {!t.reusable_now && t.not_reusable_because && (
            <span className="block text-ink3">{t.not_reusable_because}: it will be transcribed again.</span>
          )}
        </p>
      )}
      {used.length > 0 && (
        <p>
          Already used for:{' '}
          {used.map(([m, n]) => `${MODULE_LABELS[m] || m} ×${n}`).join(', ')}
          <span className="text-ink3"> (see the .clips.txt beside the video)</span>
        </p>
      )}
    </div>
  );
}
