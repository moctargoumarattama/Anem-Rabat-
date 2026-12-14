/* ==========================================================================
   ANEM Rabat — Studio Affiches Hybride HD (Canvas HTML5, 6 modèles, 0 ms, 100 % gratuit)
   Chargé uniquement sur /admin/affiches (zéro surcoût sur le reste du site).
   ========================================================================== */
(() => {
  'use strict';

  const FORMATS = {
    square: { w: 1080, h: 1080, label: '1080×1080' },
    story: { w: 1080, h: 1920, label: '1080×1920' },
  };

  const PALETTES = {
    anem: {
      label: 'vert émeraude profond, orange vif du Niger et crème lumineux',
      primary: '#0B3D2E',
      deep: '#062219',
      accent: '#E05206',
      accentLight: '#FFB578',
      accentBg: 'rgba(224, 82, 6, 0.14)',
      lightBg: '#FAF8F3',
      lightCard: '#FFFFFF',
      ink: '#0F251D',
      muted: '#4B6158',
      glassBg: 'rgba(8, 30, 23, 0.78)',
      glassBorder: 'rgba(255, 255, 255, 0.24)',
      qrDark: '#0B3D2E',
    },
    nuit: {
      label: 'bleu nuit profond, doré champagne élégant et ivoire chaud',
      primary: '#112236',
      deep: '#07101C',
      accent: '#D49A1A',
      accentLight: '#F7DC8C',
      accentBg: 'rgba(212, 154, 26, 0.16)',
      lightBg: '#FAF7F0',
      lightCard: '#FFFFFF',
      ink: '#101C2B',
      muted: '#4A596A',
      glassBg: 'rgba(9, 18, 31, 0.80)',
      glassBorder: 'rgba(247, 220, 140, 0.30)',
      qrDark: '#112236',
    },
    ivoire: {
      label: 'ivoire institutionnel chic, vert forêt ANEM et terre cuite',
      primary: '#0F4C3A',
      deep: '#082E22',
      accent: '#C84B09',
      accentLight: '#F2A36F',
      accentBg: 'rgba(15, 76, 58, 0.10)',
      lightBg: '#F6F1E6',
      lightCard: '#FFFDF8',
      ink: '#132720',
      muted: '#4E6159',
      glassBg: 'rgba(13, 46, 36, 0.78)',
      glassBorder: 'rgba(255, 248, 235, 0.28)',
      qrDark: '#0F4C3A',
    },
    moderne: {
      label: 'vert forêt moderne, vert émeraude éclatant et blanc pur',
      primary: '#0E4F3B',
      deep: '#06291E',
      accent: '#16A34A',
      accentLight: '#86EFAC',
      accentBg: 'rgba(22, 163, 74, 0.14)',
      lightBg: '#F4FAF6',
      lightCard: '#FFFFFF',
      ink: '#0D241C',
      muted: '#465F55',
      glassBg: 'rgba(8, 36, 26, 0.78)',
      glassBorder: 'rgba(134, 239, 172, 0.28)',
      qrDark: '#0E4F3B',
    },
  };

  const FONT_SANS = '"Plus Jakarta Sans", "Segoe UI", system-ui, -apple-system, sans-serif';
  const FONT_SERIF = '"Fraunces", Georgia, "Times New Roman", serif';

  const imgCache = new Map();

  function loadImageCached(src) {
    if (!src) return Promise.resolve(null);
    if (imgCache.has(src)) return imgCache.get(src);
    const p = new Promise((resolve) => {
      const img = new Image();
      img.decoding = 'async';
      img.onload = () => resolve(img);
      img.onerror = () => {
        imgCache.delete(src);
        resolve(null);
      };
      img.src = src;
    });
    imgCache.set(src, p);
    return p;
  }

  function roundedRectPath(ctx, x, y, w, h, r) {
    const rad = typeof r === 'number'
      ? { tl: r, tr: r, br: r, bl: r }
      : { tl: r.tl || 0, tr: r.tr || 0, br: r.br || 0, bl: r.bl || 0 };
    const maxR = Math.min(w / 2, h / 2);
    const tl = Math.min(rad.tl, maxR);
    const tr = Math.min(rad.tr, maxR);
    const br = Math.min(rad.br, maxR);
    const bl = Math.min(rad.bl, maxR);
    ctx.beginPath();
    ctx.moveTo(x + tl, y);
    ctx.lineTo(x + w - tr, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + tr);
    ctx.lineTo(x + w, y + h - br);
    ctx.quadraticCurveTo(x + w, y + h, x + w - br, y + h);
    ctx.lineTo(x + bl, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - bl);
    ctx.lineTo(x, y + tl);
    ctx.quadraticCurveTo(x, y, x + tl, y);
    ctx.closePath();
  }

  function drawCoverImage(ctx, img, x, y, w, h, { focusY = 0.35, zoom = 1, mode = 'cover' } = {}) {
    if (!img || !img.naturalWidth || !img.naturalHeight) return;
    ctx.save();
    ctx.beginPath();
    ctx.rect(x, y, w, h);
    ctx.clip();

    const iw = img.naturalWidth;
    const ih = img.naturalHeight;
    if (mode === 'contain') {
      const scale = Math.min(w / iw, h / ih);
      const dw = iw * scale;
      const dh = ih * scale;
      const dx = x + (w - dw) / 2;
      const dy = y + (h - dh) / 2;
      ctx.drawImage(img, dx, dy, dw, dh);
      ctx.restore();
      return;
    }

    const baseScale = Math.max(w / iw, h / ih);
    const scale = baseScale * Math.max(1, Math.min(1.6, Number(zoom) || 1));
    const dw = iw * scale;
    const dh = ih * scale;
    const dx = x + (w - dw) / 2;
    const dy = y + (h - dh) * Math.max(0, Math.min(1, focusY));
    ctx.drawImage(img, dx, dy, dw, dh);
    ctx.restore();
  }

  function wrapLines(ctx, text, maxWidth, maxLines) {
    const clean = String(text || '').replace(/\r\n/g, '\n').trim();
    if (!clean) return [];
    const lines = [];
    for (const para of clean.split('\n')) {
      const words = para.trim().split(/\s+/).filter(Boolean);
      if (!words.length) {
        if (lines.length && lines[lines.length - 1] !== '') lines.push('');
        continue;
      }
      let current = words[0];
      for (let i = 1; i < words.length; i += 1) {
        const trial = `${current} ${words[i]}`;
        if (ctx.measureText(trial).width <= maxWidth) {
          current = trial;
        } else {
          lines.push(current);
          current = words[i];
        }
      }
      lines.push(current);
    }
    while (lines.length && lines[lines.length - 1] === '') lines.pop();
    if (lines.length <= maxLines) return lines;
    const trimmed = lines.slice(0, maxLines);
    let last = trimmed[maxLines - 1].replace(/[ .,;:]+$/, '');
    while (last.length > 1 && ctx.measureText(`${last}…`).width > maxWidth) {
      last = last.slice(0, -1);
    }
    trimmed[maxLines - 1] = `${last}…`;
    return trimmed;
  }

  function fitBlock(ctx, text, { sizes, weight = 700, family = FONT_SANS, maxWidth, maxLines }) {
    const clean = String(text || '').trim();
    if (!clean) return { size: sizes[sizes.length - 1], lines: [], font: `${weight} ${sizes[sizes.length - 1]}px ${family}` };
    for (const sz of sizes) {
      const font = `${weight} ${sz}px ${family}`;
      ctx.font = font;
      const trial = wrapLines(ctx, clean, maxWidth, maxLines + 1);
      if (trial.length <= maxLines) return { size: sz, lines: trial, font };
    }
    const lastSz = sizes[sizes.length - 1];
    const font = `${weight} ${lastSz}px ${family}`;
    ctx.font = font;
    return { size: lastSz, lines: wrapLines(ctx, clean, maxWidth, maxLines), font };
  }

  function drawNigerRibbon(ctx, w, h = 11) {
    const third = Math.floor(w / 3);
    ctx.fillStyle = '#E05206';
    ctx.fillRect(0, 0, third, h);
    ctx.fillStyle = '#FFFFFF';
    ctx.fillRect(third, 0, third, h);
    ctx.fillStyle = '#0DB02B';
    ctx.fillRect(third * 2, 0, w - third * 2, h);
  }

  function drawBrandPill(ctx, logoImg, x, y, { dark = true, compact = false, palette } = {}) {
    const pillH = compact ? 74 : 84;
    const pillW = compact ? 316 : 364;
    ctx.save();
    ctx.shadowColor = 'rgba(0, 0, 0, 0.22)';
    ctx.shadowBlur = 18;
    ctx.shadowOffsetY = 6;
    roundedRectPath(ctx, x, y, pillW, pillH, pillH / 2);
    ctx.fillStyle = dark ? 'rgba(9, 34, 26, 0.86)' : 'rgba(255, 255, 255, 0.96)';
    ctx.fill();
    ctx.shadowColor = 'transparent';
    ctx.lineWidth = 2;
    ctx.strokeStyle = dark ? 'rgba(255, 255, 255, 0.28)' : 'rgba(11, 61, 46, 0.16)';
    ctx.stroke();

    const logoR = compact ? 27 : 31;
    const cx = x + 10 + logoR;
    const cy = y + pillH / 2;
    ctx.beginPath();
    ctx.arc(cx, cy, logoR, 0, Math.PI * 2);
    ctx.fillStyle = '#FFFFFF';
    ctx.fill();

    if (logoImg) {
      ctx.save();
      ctx.beginPath();
      ctx.arc(cx, cy, logoR - 2, 0, Math.PI * 2);
      ctx.clip();
      ctx.drawImage(logoImg, cx - (logoR - 2), cy - (logoR - 2), (logoR - 2) * 2, (logoR - 2) * 2);
      ctx.restore();
    }

    const tx = cx + logoR + 14;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    ctx.fillStyle = dark ? '#FFFFFF' : (palette ? palette.primary : '#0B3D2E');
    ctx.font = `800 ${compact ? 24 : 27}px ${FONT_SANS}`;
    ctx.fillText('ANEM RABAT', tx, y + (compact ? 14 : 17));
    ctx.fillStyle = dark ? 'rgba(218, 238, 229, 0.90)' : (palette ? palette.muted : '#4B6158');
    ctx.font = `600 ${compact ? 14 : 15}px ${FONT_SANS}`;
    ctx.fillText('SOUS-SECTION RABAT', tx, y + (compact ? 44 : 50));
    ctx.restore();
    return { w: pillW, h: pillH };
  }

  function drawBadgePill(ctx, text, rightX, centerY, { bg, color = '#FFFFFF' }) {
    const clean = String(text || '').trim().toUpperCase();
    if (!clean) return;
    ctx.save();
    ctx.font = `800 22px ${FONT_SANS}`;
    const tw = ctx.measureText(clean).width;
    const bw = Math.min(360, tw + 48);
    const bh = 52;
    const bx = rightX - bw;
    const by = centerY - bh / 2;
    ctx.shadowColor = 'rgba(0, 0, 0, 0.22)';
    ctx.shadowBlur = 16;
    ctx.shadowOffsetY = 5;
    roundedRectPath(ctx, bx, by, bw, bh, 26);
    ctx.fillStyle = bg;
    ctx.fill();
    ctx.shadowColor = 'transparent';
    ctx.fillStyle = color;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(clean, bx + bw / 2, centerY + 1, bw - 24);
    ctx.restore();
  }

  function drawQrCard(ctx, qrImg, x, y, size, { label = 'Scanner ici', color = '#0B3D2E', shadow = true } = {}) {
    if (!qrImg) return { w: 0, h: 0 };
    const pad = 14;
    const lblH = label ? 28 : 0;
    const cw = size + pad * 2;
    const ch = size + pad * 2 + lblH;
    ctx.save();
    if (shadow) {
      ctx.shadowColor = 'rgba(0, 0, 0, 0.22)';
      ctx.shadowBlur = 22;
      ctx.shadowOffsetY = 8;
    }
    roundedRectPath(ctx, x, y, cw, ch, 20);
    ctx.fillStyle = '#FFFFFF';
    ctx.fill();
    ctx.shadowColor = 'transparent';
    ctx.lineWidth = 1.5;
    ctx.strokeStyle = 'rgba(11, 61, 46, 0.14)';
    ctx.stroke();

    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(qrImg, x + pad, y + pad, size, size);
    ctx.imageSmoothingEnabled = true;

    if (label) {
      ctx.fillStyle = color;
      ctx.font = `700 16px ${FONT_SANS}`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(label.slice(0, 22), x + cw / 2, y + pad + size + lblH / 2 + 2, cw - 16);
    }
    ctx.restore();
    return { w: cw, h: ch };
  }

  function drawCalendarIcon(ctx, x, y, size, color) {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = 2.4;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    roundedRectPath(ctx, x, y + 3, size, size - 3, 4);
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(x, y + 9);
    ctx.lineTo(x + size, y + 9);
    ctx.moveTo(x + size * 0.28, y);
    ctx.lineTo(x + size * 0.28, y + 5);
    ctx.moveTo(x + size * 0.72, y);
    ctx.lineTo(x + size * 0.72, y + 5);
    ctx.stroke();
    ctx.restore();
  }

  function drawPinIcon(ctx, x, y, size, color) {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = 2.4;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    const cx = x + size / 2;
    const r = size * 0.36;
    ctx.beginPath();
    ctx.arc(cx, y + r + 1, r, Math.PI * 0.85, Math.PI * 0.15, false);
    ctx.lineTo(cx, y + size);
    ctx.closePath();
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(cx, y + r + 1, r * 0.34, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.restore();
  }

  function drawAmbientPattern(ctx, w, h, palette) {
    const g = ctx.createLinearGradient(0, 0, w, h);
    g.addColorStop(0, palette.primary);
    g.addColorStop(1, palette.deep);
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, w, h);

    // Lueur douce d'accent
    const rad1 = ctx.createRadialGradient(w * 0.86, h * 0.16, 20, w * 0.86, h * 0.16, w * 0.62);
    rad1.addColorStop(0, `${palette.accent}44`);
    rad1.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = rad1;
    ctx.fillRect(0, 0, w, h);

    // Anneaux géométriques fins discrets
    ctx.save();
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.08)';
    ctx.lineWidth = 2;
    [220, 340, 460].forEach((r) => {
      ctx.beginPath();
      ctx.arc(w * 0.92, h * 0.14, r, 0, Math.PI * 2);
      ctx.stroke();
    });
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.05)';
    [180, 290].forEach((r) => {
      ctx.beginPath();
      ctx.arc(w * 0.08, h * 0.88, r, 0, Math.PI * 2);
      ctx.stroke();
    });
    ctx.restore();
  }

  function drawTextBlock(ctx, lines, x, startY, lineHeight, { align = 'left', maxWidth = 900, shadow = false } = {}) {
    ctx.save();
    ctx.textAlign = align;
    ctx.textBaseline = 'top';
    let y = startY;
    for (const line of lines) {
      if (line === '') {
        y += lineHeight * 0.5;
        continue;
      }
      if (shadow) {
        ctx.save();
        ctx.fillStyle = 'rgba(0, 0, 0, 0.38)';
        ctx.fillText(line, x + 2, y + 3, maxWidth);
        ctx.restore();
      }
      ctx.fillText(line, x, y, maxWidth);
      y += lineHeight;
    }
    ctx.restore();
    return y;
  }

  function getTitleSizes(baseSizes, scale) {
    const factor = Number(scale) || 1;
    return baseSizes.map((s) => Math.round(s * factor));
  }

  function getScrimAlpha(level) {
    if (level === 'light') return 0.36;
    if (level === 'strong') return 0.74;
    return 0.54;
  }

  function getFocusY(pos) {
    if (pos === 'top') return 0.12;
    if (pos === 'bottom') return 0.85;
    return 0.42;
  }

  // =========================================================================
  // 6 MODÈLES VISUELS HD (1080×1080 & 1080×1920)
  // =========================================================================

  function renderEditorial(ctx, W, H, st, pal, assets) {
    const isStory = st.format === 'story';
    const photoH = Math.round(H * (isStory ? 0.46 : 0.48));
    const cardTop = photoH - 34;
    const padX = 68;

    // 1. Photo en haut (ou motif géométrique riche si sans photo)
    if (assets.bg) {
      drawCoverImage(ctx, assets.bg, 0, 0, W, photoH, { focusY: getFocusY(st.photoFocus), zoom: st.photoZoom });
      const vg = ctx.createLinearGradient(0, 0, 0, photoH);
      vg.addColorStop(0, 'rgba(5, 22, 17, 0.56)');
      vg.addColorStop(0.45, 'rgba(5, 22, 17, 0.10)');
      vg.addColorStop(1, 'rgba(5, 22, 17, 0.32)');
      ctx.fillStyle = vg;
      ctx.fillRect(0, 0, W, photoH);
    } else {
      drawAmbientPattern(ctx, W, photoH, pal);
    }

    if (st.showRibbon) drawNigerRibbon(ctx, W, isStory ? 12 : 10);

    const topY = isStory ? 56 : 40;
    if (st.showLogo) drawBrandPill(ctx, assets.logo, padX, topY, { dark: true, compact: !isStory, palette: pal });
    if (st.showBadge && st.badge) {
      drawBadgePill(ctx, st.badge, W - padX, topY + (isStory ? 42 : 37), { bg: pal.accent });
    }

    // 2. Carte éditoriale crème arrondie qui chevauche la photo
    ctx.save();
    ctx.shadowColor = 'rgba(0, 0, 0, 0.20)';
    ctx.shadowBlur = 32;
    ctx.shadowOffsetY = -8;
    roundedRectPath(ctx, 0, cardTop, W, H - cardTop + 20, { tl: 42, tr: 42, br: 0, bl: 0 });
    ctx.fillStyle = pal.lightBg;
    ctx.fill();
    ctx.restore();

    // Fine barre d'accent en haut de la carte
    roundedRectPath(ctx, st.align === 'center' ? W / 2 - 54 : padX, cardTop + 28, 108, 7, 4);
    ctx.fillStyle = pal.accent;
    ctx.fill();

    const qrSize = isStory ? 168 : 138;
    const hasQr = Boolean(st.showQr && assets.qr);
    const qrSpace = hasQr && st.align !== 'center' ? qrSize + 58 : 0;
    const innerW = W - padX * 2;
    const textX = st.align === 'center' ? W / 2 : padX;
    let y = cardTop + 56;

    // Sur-titre
    if (st.subtitle) {
      ctx.fillStyle = pal.accent;
      ctx.font = `800 ${isStory ? 26 : 22}px ${FONT_SANS}`;
      ctx.textAlign = st.align;
      ctx.textBaseline = 'top';
      ctx.fillText(st.subtitle.toUpperCase(), textX, y, innerW);
      y += isStory ? 42 : 34;
    }

    // Titre fort en Fraunces editorial
    const titleFit = fitBlock(ctx, st.title || 'ANEM Rabat', {
      sizes: getTitleSizes(isStory ? [76, 66, 56, 46] : [62, 54, 46, 38], st.titleScale),
      weight: 800,
      family: FONT_SERIF,
      maxWidth: innerW,
      maxLines: 3,
    });
    ctx.font = titleFit.font;
    ctx.fillStyle = pal.ink;
    y = drawTextBlock(ctx, titleFit.lines, textX, y, Math.round(titleFit.size * 1.13), { align: st.align, maxWidth: innerW });
    y += isStory ? 26 : 18;

    // Bloc Date & Lieu en pastilles lisibles
    if (st.dateText || st.locationText) {
      const boxW = innerW - (isStory ? 0 : qrSpace);
      const boxH = st.dateText && st.locationText ? (isStory ? 114 : 92) : (isStory ? 66 : 56);
      const bx = st.align === 'center' ? (W - boxW) / 2 : padX;
      roundedRectPath(ctx, bx, y, boxW, boxH, 16);
      ctx.fillStyle = pal.lightCard;
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = 'rgba(11, 61, 46, 0.14)';
      ctx.stroke();

      // Barre verticale gauche
      roundedRectPath(ctx, bx, y, 7, boxH, { tl: 16, bl: 16, tr: 0, br: 0 });
      ctx.fillStyle = pal.primary;
      ctx.fill();

      let my = y + (isStory ? 20 : 14);
      const mx = bx + 26;
      const metaMaxW = boxW - 66;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'top';
      if (st.dateText) {
        drawCalendarIcon(ctx, mx, my + 2, 22, pal.accent);
        ctx.fillStyle = pal.ink;
        ctx.font = `700 ${isStory ? 25 : 22}px ${FONT_SANS}`;
        ctx.fillText(st.dateText, mx + 34, my, metaMaxW);
        my += isStory ? 44 : 36;
      }
      if (st.locationText) {
        drawPinIcon(ctx, mx, my + 2, 22, pal.primary);
        ctx.fillStyle = pal.muted;
        ctx.font = `600 ${isStory ? 23 : 20}px ${FONT_SANS}`;
        ctx.fillText(st.locationText, mx + 34, my, metaMaxW);
      }
      y += boxH + (isStory ? 26 : 18);
    }

    // Texte libre
    if (st.body) {
      const bodyMaxW = innerW - (hasQr && !isStory && st.align !== 'center' ? qrSpace : (hasQr && isStory && st.align !== 'center' ? qrSpace : 0));
      const bodyFit = fitBlock(ctx, st.body, {
        sizes: isStory ? [30, 26, 23] : [25, 22, 19],
        weight: 500,
        family: FONT_SANS,
        maxWidth: st.align === 'center' ? innerW : bodyMaxW,
        maxLines: isStory ? 6 : 4,
      });
      ctx.font = bodyFit.font;
      ctx.fillStyle = pal.muted;
      drawTextBlock(ctx, bodyFit.lines, textX, y, Math.round(bodyFit.size * 1.42), {
        align: st.align,
        maxWidth: st.align === 'center' ? innerW : bodyMaxW,
      });
    }

    // QR Code propre en bas à droite
    if (hasQr) {
      const qx = W - padX - (qrSize + 28);
      const qy = H - (isStory ? 118 : 76) - (qrSize + 56);
      drawQrCard(ctx, assets.qr, qx, qy, qrSize, { label: st.qrLabel || 'Infos & inscription', color: pal.primary });
    }

    // Pied de page
    if (st.showFooter && st.footerText) {
      const fy = H - (isStory ? 62 : 42);
      ctx.fillStyle = pal.primary;
      ctx.font = `700 ${isStory ? 21 : 18}px ${FONT_SANS}`;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillText(st.footerText, padX, fy, W - padX * 2 - (hasQr ? qrSize + 40 : 0));
    }
  }

  function renderCommunique(ctx, W, H, st, pal, assets) {
    const isStory = st.format === 'story';
    const padX = 86;

    // 1. Fond papier crème chic + filigrane photo ultra-léger optionnel
    ctx.fillStyle = pal.lightBg;
    ctx.fillRect(0, 0, W, H);
    if (assets.bg) {
      ctx.save();
      ctx.globalAlpha = 0.08;
      drawCoverImage(ctx, assets.bg, 0, 0, W, H, { focusY: getFocusY(st.photoFocus), zoom: st.photoZoom });
      ctx.restore();
    }

    if (st.showRibbon) drawNigerRibbon(ctx, W, isStory ? 14 : 11);

    // Double cadre institutionnel élégant
    const m1 = 36;
    const m2 = 48;
    ctx.strokeStyle = pal.primary;
    ctx.lineWidth = 3;
    roundedRectPath(ctx, m1, m1 + 10, W - m1 * 2, H - m1 * 2 - 10, 22);
    ctx.stroke();

    ctx.strokeStyle = `${pal.accent}88`;
    ctx.lineWidth = 1.5;
    roundedRectPath(ctx, m2, m2 + 10, W - m2 * 2, H - m2 * 2 - 10, 16);
    ctx.stroke();

    let y = isStory ? 105 : 80;

    // En-tête officiel centré avec sceau logo ANEM
    if (st.showLogo) {
      const logoR = isStory ? 62 : 50;
      const cx = W / 2;
      const cy = y + logoR;
      ctx.save();
      ctx.shadowColor = 'rgba(11, 61, 46, 0.16)';
      ctx.shadowBlur = 20;
      ctx.shadowOffsetY = 6;
      ctx.beginPath();
      ctx.arc(cx, cy, logoR + 6, 0, Math.PI * 2);
      ctx.fillStyle = '#FFFFFF';
      ctx.fill();
      ctx.lineWidth = 3;
      ctx.strokeStyle = pal.primary;
      ctx.stroke();
      ctx.restore();
      if (assets.logo) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(cx, cy, logoR, 0, Math.PI * 2);
        ctx.clip();
        ctx.drawImage(assets.logo, cx - logoR, cy - logoR, logoR * 2, logoR * 2);
        ctx.restore();
      }
      y = cy + logoR + 20;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'top';
      ctx.fillStyle = pal.primary;
      ctx.font = `800 ${isStory ? 28 : 24}px ${FONT_SANS}`;
      ctx.fillText('ANEM RABAT', W / 2, y);
      y += isStory ? 36 : 30;
      ctx.fillStyle = pal.muted;
      ctx.font = `600 ${isStory ? 18 : 15}px ${FONT_SANS}`;
      ctx.fillText('ASSOCIATION DES NIGÉRIENS ÉLÈVES, ÉTUDIANTS ET STAGIAIRES AU MAROC', W / 2, y, W - padX * 2);
      y += isStory ? 44 : 32;
    }

    // Pastille centrale officielle (ex: COMMUNIQUÉ / IMPORTANT)
    const kickerText = (st.badge || st.subtitle || 'COMMUNIQUÉ OFFICIEL').trim().toUpperCase();
    if (kickerText) {
      ctx.save();
      ctx.font = `800 ${isStory ? 22 : 19}px ${FONT_SANS}`;
      const kw = Math.min(W - padX * 2, ctx.measureText(kickerText).width + 56);
      const kh = isStory ? 48 : 42;
      roundedRectPath(ctx, (W - kw) / 2, y, kw, kh, kh / 2);
      ctx.fillStyle = pal.accent;
      ctx.fill();
      ctx.fillStyle = '#FFFFFF';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(kickerText, W / 2, y + kh / 2 + 1, kw - 24);
      ctx.restore();
      y += kh + (isStory ? 42 : 28);
    }

    // Titre solennel
    const innerW = W - padX * 2;
    const textX = st.align === 'left' ? padX : W / 2;
    const alignMode = st.align === 'left' ? 'left' : 'center';
    const titleFit = fitBlock(ctx, st.title || 'Communiqué du Bureau Exécutif', {
      sizes: getTitleSizes(isStory ? [68, 58, 50, 42] : [54, 46, 40, 34], st.titleScale),
      weight: 800,
      family: FONT_SERIF,
      maxWidth: innerW,
      maxLines: 3,
    });
    ctx.font = titleFit.font;
    ctx.fillStyle = pal.ink;
    y = drawTextBlock(ctx, titleFit.lines, textX, y, Math.round(titleFit.size * 1.18), { align: alignMode, maxWidth: innerW });
    y += isStory ? 28 : 20;

    // Filet fin ornemental
    ctx.fillStyle = pal.primary;
    ctx.fillRect(alignMode === 'center' ? W / 2 - 70 : padX, y, 140, 4);
    y += isStory ? 34 : 24;

    // Encart Date & Lieu
    if (st.dateText || st.locationText) {
      const boxH = st.dateText && st.locationText ? (isStory ? 116 : 90) : (isStory ? 66 : 56);
      roundedRectPath(ctx, padX, y, innerW, boxH, 16);
      ctx.fillStyle = pal.accentBg;
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = `${pal.primary}33`;
      ctx.stroke();

      let my = y + (isStory ? 20 : 14);
      ctx.textAlign = 'center';
      ctx.textBaseline = 'top';
      if (st.dateText) {
        ctx.fillStyle = pal.primary;
        ctx.font = `800 ${isStory ? 26 : 22}px ${FONT_SANS}`;
        ctx.fillText(st.dateText, W / 2, my, innerW - 40);
        my += isStory ? 44 : 34;
      }
      if (st.locationText) {
        ctx.fillStyle = pal.ink;
        ctx.font = `600 ${isStory ? 24 : 20}px ${FONT_SANS}`;
        ctx.fillText(st.locationText, W / 2, my, innerW - 40);
      }
      y += boxH + (isStory ? 34 : 24);
    }

    // Corps du communiqué
    const hasQr = Boolean(st.showQr && assets.qr);
    const qrSize = isStory ? 160 : 126;
    const footerZone = isStory ? 260 : (hasQr ? 210 : 115);
    const availBodyH = Math.max(120, H - footerZone - y);
    if (st.body) {
      const bodyMaxLines = Math.max(3, Math.min(12, Math.floor(availBodyH / (isStory ? 44 : 34))));
      const bodyFit = fitBlock(ctx, st.body, {
        sizes: isStory ? [32, 28, 25, 22] : [26, 23, 20, 18],
        weight: 500,
        family: FONT_SANS,
        maxWidth: innerW,
        maxLines: bodyMaxLines,
      });
      ctx.font = bodyFit.font;
      ctx.fillStyle = pal.ink;
      drawTextBlock(ctx, bodyFit.lines, textX, y, Math.round(bodyFit.size * 1.48), { align: alignMode, maxWidth: innerW });
    }

    // Bas de page officiel + QR
    const bottomY = H - 82;
    if (hasQr) {
      const qx = W - padX - (qrSize + 28);
      const qy = H - 72 - (qrSize + 56);
      drawQrCard(ctx, assets.qr, qx, qy, qrSize, { label: st.qrLabel || 'Plus d\'infos', color: pal.primary });
    }

    if (st.showFooter && st.footerText) {
      ctx.fillStyle = pal.primary;
      ctx.font = `700 ${isStory ? 22 : 18}px ${FONT_SANS}`;
      ctx.textAlign = hasQr ? 'left' : 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(
        st.footerText,
        hasQr ? padX : W / 2,
        bottomY - 12,
        hasQr ? innerW - qrSize - 56 : innerW,
      );
    }
  }

  function renderGlass(ctx, W, H, st, pal, assets) {
    const isStory = st.format === 'story';
    const padX = 56;

    // 1. Fond photo plein écran ou dégradé riche
    if (assets.bg) {
      drawCoverImage(ctx, assets.bg, 0, 0, W, H, { focusY: getFocusY(st.photoFocus), zoom: st.photoZoom });
      const alpha = getScrimAlpha(st.scrim);
      const g = ctx.createLinearGradient(0, 0, 0, H);
      g.addColorStop(0, `rgba(6, 24, 18, ${(alpha * 0.65).toFixed(2)})`);
      g.addColorStop(0.38, `rgba(6, 24, 18, ${(alpha * 0.25).toFixed(2)})`);
      g.addColorStop(1, `rgba(6, 24, 18, ${Math.min(0.88, alpha + 0.24).toFixed(2)})`);
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, W, H);
    } else {
      drawAmbientPattern(ctx, W, H, pal);
    }

    if (st.showRibbon) drawNigerRibbon(ctx, W, isStory ? 12 : 10);

    const topY = isStory ? 58 : 42;
    if (st.showLogo) drawBrandPill(ctx, assets.logo, padX, topY, { dark: true, palette: pal });
    if (st.showBadge && st.badge) {
      drawBadgePill(ctx, st.badge, W - padX, topY + 42, { bg: pal.accent });
    }

    // 2. Mesure du contenu pour dimensionner la carte verre dépoli exactement
    const cardW = W - padX * 2;
    const cardPad = isStory ? 50 : 42;
    const hasQr = Boolean(st.showQr && assets.qr);
    const qrSize = isStory ? 156 : 132;
    const qrColW = hasQr && st.align !== 'center' ? qrSize + 52 : 0;
    const fullInnerW = cardW - cardPad * 2;
    const bodyInnerW = fullInnerW - qrColW;

    const titleFit = fitBlock(ctx, st.title || 'ANEM Rabat', {
      sizes: getTitleSizes(isStory ? [72, 62, 52, 44] : [60, 52, 44, 38], st.titleScale),
      weight: 800,
      family: FONT_SANS,
      maxWidth: fullInnerW,
      maxLines: 3,
    });
    const bodyFit = st.body
      ? fitBlock(ctx, st.body, {
          sizes: isStory ? [29, 25, 22] : [24, 21, 19],
          weight: 500,
          family: FONT_SANS,
          maxWidth: bodyInnerW,
          maxLines: isStory ? 6 : 4,
        })
      : { size: 22, lines: [], font: '' };

    const titleH = titleFit.lines.length * Math.round(titleFit.size * 1.15);
    const metaH = (st.dateText ? (isStory ? 40 : 34) : 0) + (st.locationText ? (isStory ? 38 : 32) : 0);
    const bodyH = bodyFit.lines.length * Math.round(bodyFit.size * 1.42);
    const contentH =
      (st.subtitle ? 38 : 0) +
      titleH +
      24 +
      (metaH ? metaH + 18 : 0) +
      Math.max(bodyH, hasQr ? qrSize + 54 : 0) +
      (st.showFooter && st.footerText ? 44 : 10);
    const cardH = Math.min(H - topY - 140, contentH + cardPad * 2);
    const cardY = H - (isStory ? 74 : 52) - cardH;

    // Carte verre dépoli moderne
    ctx.save();
    ctx.shadowColor = 'rgba(0, 0, 0, 0.34)';
    ctx.shadowBlur = 40;
    ctx.shadowOffsetY = 14;
    roundedRectPath(ctx, padX, cardY, cardW, cardH, 32);
    ctx.fillStyle = pal.glassBg;
    ctx.fill();
    ctx.shadowColor = 'transparent';
    ctx.lineWidth = 2;
    ctx.strokeStyle = pal.glassBorder;
    ctx.stroke();

    // Liseré accent sur le bord supérieur gauche de la carte
    roundedRectPath(ctx, padX + cardPad, cardY, 128, 7, { tl: 0, tr: 0, br: 6, bl: 6 });
    ctx.fillStyle = pal.accent;
    ctx.fill();
    ctx.restore();

    const textX = st.align === 'center' ? W / 2 : padX + cardPad;
    let y = cardY + cardPad;

    if (st.subtitle) {
      ctx.fillStyle = pal.accentLight;
      ctx.font = `800 ${isStory ? 24 : 21}px ${FONT_SANS}`;
      ctx.textAlign = st.align;
      ctx.textBaseline = 'top';
      ctx.fillText(st.subtitle.toUpperCase(), textX, y, fullInnerW);
      y += 38;
    }

    ctx.font = titleFit.font;
    ctx.fillStyle = '#FFFFFF';
    y = drawTextBlock(ctx, titleFit.lines, textX, y, Math.round(titleFit.size * 1.15), {
      align: st.align,
      maxWidth: fullInnerW,
      shadow: true,
    });
    y += 18;

    // Ligne d'accent
    roundedRectPath(ctx, st.align === 'center' ? W / 2 - 48 : padX + cardPad, y, 96, 5, 3);
    ctx.fillStyle = pal.accent;
    ctx.fill();
    y += 22;

    if (st.dateText) {
      if (st.align !== 'center') drawCalendarIcon(ctx, padX + cardPad, y + 3, 21, pal.accentLight);
      ctx.fillStyle = '#FFE4CE';
      ctx.font = `700 ${isStory ? 26 : 22}px ${FONT_SANS}`;
      ctx.textAlign = st.align;
      ctx.textBaseline = 'top';
      ctx.fillText(st.dateText, st.align === 'center' ? textX : padX + cardPad + 32, y, bodyInnerW - 32);
      y += isStory ? 40 : 34;
    }
    if (st.locationText) {
      if (st.align !== 'center') drawPinIcon(ctx, padX + cardPad, y + 3, 21, pal.accentLight);
      ctx.fillStyle = '#D7EFE5';
      ctx.font = `600 ${isStory ? 24 : 20}px ${FONT_SANS}`;
      ctx.textAlign = st.align;
      ctx.textBaseline = 'top';
      ctx.fillText(st.locationText, st.align === 'center' ? textX : padX + cardPad + 32, y, bodyInnerW - 32);
      y += isStory ? 42 : 34;
    }

    if (bodyFit.lines.length) {
      ctx.font = bodyFit.font;
      ctx.fillStyle = 'rgba(241, 248, 245, 0.94)';
      drawTextBlock(ctx, bodyFit.lines, textX, y, Math.round(bodyFit.size * 1.42), {
        align: st.align,
        maxWidth: bodyInnerW,
      });
    }

    if (hasQr) {
      const qx = padX + cardW - cardPad - (qrSize + 28);
      const qy = cardY + cardH - cardPad - (qrSize + 56);
      drawQrCard(ctx, assets.qr, qx, qy, qrSize, { label: st.qrLabel || 'Infos & inscription', color: pal.primary });
    }

    if (st.showFooter && st.footerText) {
      ctx.fillStyle = 'rgba(214, 234, 225, 0.85)';
      ctx.font = `600 ${isStory ? 20 : 17}px ${FONT_SANS}`;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'bottom';
      ctx.fillText(st.footerText, padX + cardPad, cardY + cardH - 22, bodyInnerW);
    }
  }

  function renderSplit(ctx, W, H, st, pal, assets) {
    const isStory = st.format === 'story';
    const padX = 64;

    // 1. Fond dynamique bicolore + arcs géométriques
    drawAmbientPattern(ctx, W, H, pal);

    // Forme diagonale d'accent en bas à droite
    ctx.save();
    ctx.beginPath();
    ctx.moveTo(W * 0.58, H);
    ctx.lineTo(W, H * 0.68);
    ctx.lineTo(W, H);
    ctx.closePath();
    ctx.fillStyle = `${pal.accent}24`;
    ctx.fill();
    ctx.restore();

    if (st.showRibbon) drawNigerRibbon(ctx, W, isStory ? 12 : 10);

    const topY = isStory ? 54 : 38;
    if (st.showLogo) drawBrandPill(ctx, assets.logo, padX, topY, { dark: true, compact: !isStory, palette: pal });
    if (st.showBadge && st.badge) {
      drawBadgePill(ctx, st.badge, W - padX, topY + (isStory ? 42 : 37), { bg: pal.accent });
    }

    // 2. Photo encadrée stylisée avec ombre portée et cadre blanc fin
    const frameY = topY + (isStory ? 116 : 98);
    const frameW = W - padX * 2;
    const frameH = Math.round(H * (isStory ? 0.34 : 0.36));

    ctx.save();
    // Accent décalé derrière la photo (effet graphique moderne)
    roundedRectPath(ctx, padX + 14, frameY + 14, frameW, frameH, 28);
    ctx.fillStyle = pal.accent;
    ctx.fill();

    ctx.shadowColor = 'rgba(0, 0, 0, 0.34)';
    ctx.shadowBlur = 32;
    ctx.shadowOffsetY = 12;
    roundedRectPath(ctx, padX, frameY, frameW, frameH, 28);
    ctx.fillStyle = '#0D2C22';
    ctx.fill();
    ctx.shadowColor = 'transparent';

    ctx.save();
    roundedRectPath(ctx, padX, frameY, frameW, frameH, 28);
    ctx.clip();
    if (assets.bg) {
      drawCoverImage(ctx, assets.bg, padX, frameY, frameW, frameH, { focusY: getFocusY(st.photoFocus), zoom: st.photoZoom });
    } else {
      const fg = ctx.createLinearGradient(padX, frameY, padX + frameW, frameY + frameH);
      fg.addColorStop(0, pal.accent);
      fg.addColorStop(1, pal.primary);
      ctx.fillStyle = fg;
      ctx.fillRect(padX, frameY, frameW, frameH);
    }
    ctx.restore();

    roundedRectPath(ctx, padX, frameY, frameW, frameH, 28);
    ctx.lineWidth = 4;
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.90)';
    ctx.stroke();
    ctx.restore();

    // 3. Typographie forte en dessous
    let y = frameY + frameH + (isStory ? 54 : 38);
    const hasQr = Boolean(st.showQr && assets.qr);
    const qrSize = isStory ? 164 : 132;
    const innerW = W - padX * 2;
    const qrColW = hasQr && st.align !== 'center' ? qrSize + 48 : 0;
    const textX = st.align === 'center' ? W / 2 : padX;

    if (st.subtitle) {
      ctx.fillStyle = pal.accentLight;
      ctx.font = `800 ${isStory ? 26 : 22}px ${FONT_SANS}`;
      ctx.textAlign = st.align;
      ctx.textBaseline = 'top';
      ctx.fillText(st.subtitle.toUpperCase(), textX, y, innerW);
      y += isStory ? 40 : 32;
    }

    const titleFit = fitBlock(ctx, st.title || 'ANEM Rabat', {
      sizes: getTitleSizes(isStory ? [76, 66, 56, 46] : [60, 52, 44, 36], st.titleScale),
      weight: 800,
      family: FONT_SANS,
      maxWidth: innerW,
      maxLines: 3,
    });
    ctx.font = titleFit.font;
    ctx.fillStyle = '#FFFFFF';
    y = drawTextBlock(ctx, titleFit.lines, textX, y, Math.round(titleFit.size * 1.12), {
      align: st.align,
      maxWidth: innerW,
      shadow: true,
    });
    y += isStory ? 28 : 18;

    // Bandeau vif Date & Lieu
    const metaParts = [st.dateText, st.locationText].filter(Boolean);
    if (metaParts.length) {
      const stripW = innerW - qrColW;
      const stripH = isStory ? 70 : 54;
      const sx = st.align === 'center' ? (W - stripW) / 2 : padX;
      roundedRectPath(ctx, sx, y, stripW, stripH, 14);
      ctx.fillStyle = pal.accent;
      ctx.fill();
      ctx.fillStyle = '#FFFFFF';
      ctx.font = `800 ${isStory ? 24 : 20}px ${FONT_SANS}`;
      ctx.textAlign = st.align;
      ctx.textBaseline = 'middle';
      ctx.fillText(metaParts.join('  •  '), st.align === 'center' ? W / 2 : sx + 22, y + stripH / 2 + 1, stripW - 44);
      y += stripH + (isStory ? 28 : 18);
    }

    if (st.body) {
      const bodyMaxW = innerW - qrColW;
      const bodyFit = fitBlock(ctx, st.body, {
        sizes: isStory ? [30, 26, 23] : [24, 21, 19],
        weight: 500,
        family: FONT_SANS,
        maxWidth: bodyMaxW,
        maxLines: isStory ? 5 : 3,
      });
      ctx.font = bodyFit.font;
      ctx.fillStyle = 'rgba(235, 246, 241, 0.92)';
      drawTextBlock(ctx, bodyFit.lines, textX, y, Math.round(bodyFit.size * 1.4), {
        align: st.align,
        maxWidth: bodyMaxW,
      });
    }

    if (hasQr) {
      const qx = W - padX - (qrSize + 28);
      const qy = H - (isStory ? 96 : 64) - (qrSize + 56);
      drawQrCard(ctx, assets.qr, qx, qy, qrSize, { label: st.qrLabel || 'Scanner ici', color: pal.primary });
    }

    if (st.showFooter && st.footerText) {
      ctx.fillStyle = 'rgba(212, 232, 223, 0.84)';
      ctx.font = `600 ${isStory ? 21 : 18}px ${FONT_SANS}`;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'bottom';
      ctx.fillText(st.footerText, padX, H - (isStory ? 44 : 28), innerW - qrColW);
    }
  }

  function renderAlerte(ctx, W, H, st, pal, assets) {
    const isStory = st.format === 'story';
    const padX = 76;

    // 1. Fond graphique statement sans photo requise (photo subtile en filigrane si fournie)
    drawAmbientPattern(ctx, W, H, pal);
    if (assets.bg) {
      ctx.save();
      ctx.globalAlpha = 0.22;
      drawCoverImage(ctx, assets.bg, 0, 0, W, H, { focusY: getFocusY(st.photoFocus), zoom: st.photoZoom });
      ctx.restore();
    }

    if (st.showRibbon) drawNigerRibbon(ctx, W, isStory ? 14 : 11);

    const topY = isStory ? 64 : 46;
    if (st.showLogo) drawBrandPill(ctx, assets.logo, padX, topY, { dark: true, palette: pal });
    if (st.showBadge && st.badge) {
      drawBadgePill(ctx, st.badge, W - padX, topY + 42, { bg: pal.accent });
    }

    const innerW = W - padX * 2;
    const textX = st.align === 'center' ? W / 2 : padX;
    let y = isStory ? 290 : 210;

    if (st.subtitle) {
      ctx.fillStyle = pal.accentLight;
      ctx.font = `800 ${isStory ? 28 : 24}px ${FONT_SANS}`;
      ctx.textAlign = st.align;
      ctx.textBaseline = 'top';
      ctx.fillText(st.subtitle.toUpperCase(), textX, y, innerW);
      y += isStory ? 48 : 38;
    }

    // Très grand titre statement
    const titleFit = fitBlock(ctx, st.title || 'ANEM Rabat', {
      sizes: getTitleSizes(isStory ? [92, 80, 68, 56] : [78, 68, 58, 48], st.titleScale),
      weight: 800,
      family: FONT_SANS,
      maxWidth: innerW,
      maxLines: 4,
    });
    ctx.font = titleFit.font;
    ctx.fillStyle = '#FFFFFF';
    y = drawTextBlock(ctx, titleFit.lines, textX, y, Math.round(titleFit.size * 1.1), {
      align: st.align,
      maxWidth: innerW,
      shadow: true,
    });
    y += isStory ? 34 : 24;

    roundedRectPath(ctx, st.align === 'center' ? W / 2 - 64 : padX, y, 128, 8, 4);
    ctx.fillStyle = pal.accent;
    ctx.fill();
    y += isStory ? 40 : 30;

    // Encart info verre léger
    if (st.dateText || st.locationText) {
      const boxH = st.dateText && st.locationText ? (isStory ? 124 : 102) : (isStory ? 72 : 62);
      roundedRectPath(ctx, padX, y, innerW, boxH, 20);
      ctx.fillStyle = 'rgba(255, 255, 255, 0.11)';
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.24)';
      ctx.stroke();

      let my = y + (isStory ? 22 : 16);
      ctx.textAlign = st.align;
      ctx.textBaseline = 'top';
      if (st.dateText) {
        ctx.fillStyle = '#FFFFFF';
        ctx.font = `800 ${isStory ? 28 : 24}px ${FONT_SANS}`;
        ctx.fillText(st.dateText, textX, my, innerW - 44);
        my += isStory ? 46 : 38;
      }
      if (st.locationText) {
        ctx.fillStyle = pal.accentLight;
        ctx.font = `700 ${isStory ? 25 : 21}px ${FONT_SANS}`;
        ctx.fillText(st.locationText, textX, my, innerW - 44);
      }
      y += boxH + (isStory ? 36 : 26);
    }

    const hasQr = Boolean(st.showQr && assets.qr);
    const qrSize = isStory ? 172 : 138;
    const qrColW = hasQr && st.align !== 'center' ? qrSize + 52 : 0;

    if (st.body) {
      const bodyMaxW = innerW - qrColW;
      const bodyFit = fitBlock(ctx, st.body, {
        sizes: isStory ? [34, 30, 26] : [27, 24, 21],
        weight: 500,
        family: FONT_SANS,
        maxWidth: bodyMaxW,
        maxLines: isStory ? 6 : 4,
      });
      ctx.font = bodyFit.font;
      ctx.fillStyle = 'rgba(240, 248, 244, 0.94)';
      drawTextBlock(ctx, bodyFit.lines, textX, y, Math.round(bodyFit.size * 1.44), {
        align: st.align,
        maxWidth: bodyMaxW,
      });
    }

    if (hasQr) {
      const qx = W - padX - (qrSize + 28);
      const qy = H - (isStory ? 110 : 72) - (qrSize + 56);
      drawQrCard(ctx, assets.qr, qx, qy, qrSize, { label: st.qrLabel || 'Infos & inscription', color: pal.primary });
    }

    if (st.showFooter && st.footerText) {
      ctx.fillStyle = 'rgba(215, 236, 227, 0.86)';
      ctx.font = `600 ${isStory ? 22 : 19}px ${FONT_SANS}`;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'bottom';
      ctx.fillText(st.footerText, padX, H - (isStory ? 54 : 36), innerW - qrColW);
    }
  }

  function renderHabillage(ctx, W, H, st, pal, assets) {
    const isStory = st.format === 'story';
    const pad = 42;

    // 1. Affiche IA / Canva importée (mode cover ou contain sans rognage)
    ctx.fillStyle = pal.deep;
    ctx.fillRect(0, 0, W, H);
    if (assets.bg) {
      drawCoverImage(ctx, assets.bg, 0, 0, W, H, {
        focusY: getFocusY(st.photoFocus),
        zoom: st.imageFit === 'contain' ? 1 : st.photoZoom,
        mode: st.imageFit === 'contain' ? 'contain' : 'cover',
      });
    } else {
      drawAmbientPattern(ctx, W, H, pal);
      ctx.save();
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillStyle = 'rgba(255, 255, 255, 0.88)';
      ctx.font = `700 32px ${FONT_SANS}`;
      ctx.fillText('Importez votre image IA ou Canva', W / 2, H / 2 - 22);
      ctx.fillStyle = 'rgba(218, 236, 228, 0.78)';
      ctx.font = `500 22px ${FONT_SANS}`;
      ctx.fillText('Le studio posera le vrai logo ANEM Rabat et le QR code', W / 2, H / 2 + 24);
      ctx.restore();
    }

    if (st.showRibbon) drawNigerRibbon(ctx, W, isStory ? 12 : 10);

    // 2. Logo officiel ANEM au coin choisi
    if (st.showLogo) {
      const pillW = 316;
      const pillH = 74;
      let lx = pad;
      let ly = pad + 8;
      if (st.logoCorner === 'tr') lx = W - pad - pillW;
      else if (st.logoCorner === 'tc') lx = (W - pillW) / 2;
      else if (st.logoCorner === 'bl') ly = H - pad - pillH - (st.showFooter && st.footerText ? 54 : 0);
      drawBrandPill(ctx, assets.logo, lx, ly, { dark: true, compact: true, palette: pal });
    }

    // Badge optionnel (si coin libre)
    if (st.showBadge && st.badge) {
      const badgeX = st.logoCorner === 'tr' ? pad + 260 : W - pad;
      drawBadgePill(ctx, st.badge, badgeX, pad + 45, { bg: pal.accent });
    }

    // 3. Pied de page discret en bandeau fin
    const footerH = st.showFooter && st.footerText ? 56 : 0;
    if (footerH) {
      ctx.fillStyle = 'rgba(7, 26, 20, 0.86)';
      ctx.fillRect(0, H - footerH, W, footerH);
      ctx.fillStyle = '#FFFFFF';
      ctx.font = `700 21px ${FONT_SANS}`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(st.footerText, W / 2, H - footerH / 2 + 1, W - 80);
    }

    // 4. QR code scannable au coin choisi
    if (st.showQr && assets.qr) {
      const qrSize = isStory ? 156 : 132;
      const cw = qrSize + 28;
      const ch = qrSize + 56;
      let qx = W - pad - cw;
      let qy = H - pad - ch - footerH;
      if (st.qrCorner === 'bl') qx = pad;
      else if (st.qrCorner === 'tr') {
        qx = W - pad - cw;
        qy = pad + 8;
      }
      drawQrCard(ctx, assets.qr, qx, qy, qrSize, { label: st.qrLabel || 'Infos & site', color: pal.primary });
    }
  }

  const RENDERERS = {
    editorial: renderEditorial,
    communique: renderCommunique,
    glass: renderGlass,
    split: renderSplit,
    alerte: renderAlerte,
    habillage: renderHabillage,
  };

  // =========================================================================
  // MONTAGE INTERACTIF DU STUDIO (/admin/affiches)
  // =========================================================================
  function mount(root) {
    if (!root || root.dataset.studioMounted === '1') return;
    root.dataset.studioMounted = '1';

    const form = root.querySelector('#poster-form');
    const canvas = root.querySelector('#poster-canvas');
    const statusEl = root.querySelector('#poster-preview-status');
    const dlBtn = root.querySelector('#poster-download-btn');
    const shareBtn = root.querySelector('#poster-share-btn');
    const zoomBtn = root.querySelector('#poster-zoom-btn');
    const presetSelect = root.querySelector('#poster-event-preset');

    const photoInput = root.querySelector('#p-photo');
    const photoBar = root.querySelector('#p-photo-bar');
    const photoName = root.querySelector('#p-photo-name');
    const photoClearBtn = root.querySelector('#p-photo-clear');
    const gallerySelect = root.querySelector('#p-gallery-bg');
    const zoomRange = root.querySelector('#p-photo-zoom');
    const zoomVal = root.querySelector('#p-photo-zoom-val');

    const habillageGroup = root.querySelector('#poster-habillage-opts');
    const textFieldsWrap = root.querySelector('#poster-text-fields');

    // Outils IA gratuits (texte + prompt)
    const aiIdeaInput = root.querySelector('#p-ai-idea');
    const aiCopyBtn = root.querySelector('#p-ai-copy-btn');
    const aiPromptBtn = root.querySelector('#p-ai-prompt-btn');
    const aiPromptBox = root.querySelector('#p-ai-prompt-box');
    const aiPromptOut = root.querySelector('#p-ai-prompt-out');
    const aiPromptCopyBtn = root.querySelector('#p-ai-prompt-copy');

    if (!form || !canvas) return;
    const ctx = canvas.getContext('2d');

    let uploadedObjUrl = '';
    let qrImg = null;
    let lastQrKey = '';
    let qrTimer = null;
    let renderRaf = 0;

    const notify = (msg, cat = 'info', title = 'Affiche') => {
      if (window.ANEM && typeof window.ANEM.toast === 'function') {
        window.ANEM.toast(msg, cat, { title });
      }
    };

    const readState = () => {
      const checkedVal = (name, fallback) => {
        const el = form.querySelector(`input[name="${name}"]:checked`);
        return el ? el.value : fallback;
      };
      const val = (id, fallback = '') => {
        const el = form.querySelector(id);
        return el ? el.value : fallback;
      };
      const isChecked = (id, fallback = true) => {
        const el = form.querySelector(id);
        return el ? el.checked : fallback;
      };

      return {
        template: checkedVal('template', 'editorial'),
        palette: checkedVal('palette', 'anem'),
        format: val('#p-format', 'square'),
        scrim: val('#p-scrim', 'medium'),
        photoFocus: val('#p-photo-focus', 'center'),
        photoZoom: Number(val('#p-photo-zoom', '100')) / 100,
        imageFit: val('#p-image-fit', 'cover'),
        galleryUrl: val('#p-gallery-bg', ''),
        subtitle: val('#p-sub', ''),
        badge: val('#p-badge', ''),
        title: val('#p-title', ''),
        dateText: val('#p-date', ''),
        locationText: val('#p-loc', ''),
        body: val('#p-body', ''),
        footerText: val('#p-footer', ''),
        qrUrl: val('#p-qr', '').trim(),
        qrLabel: val('#p-qr-label', 'Infos & inscription').trim(),
        align: checkedVal('text_align', 'left'),
        titleScale: Number(val('#p-title-scale', '1')),
        showLogo: isChecked('#p-show-logo', true),
        showRibbon: isChecked('#p-show-ribbon', true),
        showBadge: isChecked('#p-show-badge', true),
        showQr: isChecked('#p-show-qr', true),
        showFooter: isChecked('#p-show-footer', true),
        logoCorner: val('#p-logo-corner', 'tl'),
        qrCorner: val('#p-qr-corner', 'br'),
        outputFormat: val('#p-out', 'jpeg'),
      };
    };

    const syncContextualPanels = (st) => {
      const isHab = st.template === 'habillage';
      if (habillageGroup) habillageGroup.hidden = !isHab;
      if (textFieldsWrap) textFieldsWrap.classList.toggle('is-dimmed-for-habillage', isHab);
      if (zoomVal && zoomRange) {
        zoomVal.textContent = `${zoomRange.value} %`;
      }
    };

    const ensureQrLoaded = (st, pal) => {
      if (!st.showQr || !st.qrUrl) {
        qrImg = null;
        lastQrKey = '';
        return;
      }
      const key = `${st.qrUrl}|${pal.qrDark}`;
      if (key === lastQrKey) return;
      window.clearTimeout(qrTimer);
      qrTimer = window.setTimeout(async () => {
        const src = `/admin/affiches/qr.png?url=${encodeURIComponent(st.qrUrl)}&dark=${encodeURIComponent(pal.qrDark)}`;
        const loaded = await loadImageCached(src);
        if (loaded) {
          lastQrKey = key;
          qrImg = loaded;
          scheduleRender();
        }
      }, 220);
    };

    const renderNow = async () => {
      const st = readState();
      const pal = PALETTES[st.palette] || PALETTES.anem;
      const dim = FORMATS[st.format] || FORMATS.square;
      syncContextualPanels(st);
      ensureQrLoaded(st, pal);

      if (canvas.width !== dim.w || canvas.height !== dim.h) {
        canvas.width = dim.w;
        canvas.height = dim.h;
      }

      const bgSrc = uploadedObjUrl || st.galleryUrl || '';
      const [logoImg, bgImg] = await Promise.all([
        st.showLogo ? loadImageCached('/static/uploads/brand/logo-anem.webp') : Promise.resolve(null),
        bgSrc ? loadImageCached(bgSrc) : Promise.resolve(null),
      ]);

      ctx.clearRect(0, 0, dim.w, dim.h);
      const drawFn = RENDERERS[st.template] || RENDERERS.editorial;
      drawFn(ctx, dim.w, dim.h, st, pal, { logo: logoImg, bg: bgImg, qr: qrImg });

      if (statusEl) {
        statusEl.textContent = `Aperçu HD prêt ✓ (${dim.label})`;
      }
    };

    const scheduleRender = () => {
      if (renderRaf) window.cancelAnimationFrame(renderRaf);
      renderRaf = window.requestAnimationFrame(() => {
        renderRaf = 0;
        renderNow();
      });
    };

    // Gestion photo locale + bouton Retirer
    const syncPhotoBar = () => {
      if (!photoInput || !photoBar) return;
      const f = photoInput.files && photoInput.files[0];
      if (f) {
        if (uploadedObjUrl) URL.revokeObjectURL(uploadedObjUrl);
        uploadedObjUrl = URL.createObjectURL(f);
        if (photoName) photoName.textContent = f.name;
        photoBar.hidden = false;
      } else {
        if (uploadedObjUrl) {
          URL.revokeObjectURL(uploadedObjUrl);
          uploadedObjUrl = '';
        }
        if (photoName) photoName.textContent = '';
        photoBar.hidden = true;
      }
    };

    if (photoClearBtn && photoInput) {
      photoClearBtn.addEventListener('click', () => {
        photoInput.value = '';
        syncPhotoBar();
        notify("Photo locale retirée de l'affiche.", 'info');
        scheduleRender();
      });
    }

    if (photoInput) {
      photoInput.addEventListener('change', () => {
        syncPhotoBar();
        if (photoInput.files && photoInput.files.length) {
          notify("Photo chargée sur l'affiche ✓", 'success');
        }
        scheduleRender();
      });
    }

    if (gallerySelect) {
      gallerySelect.addEventListener('change', () => {
        // Si l'utilisateur choisit une photo de la galerie, on retire la photo locale pour afficher son choix
        if (photoInput && photoInput.files && photoInput.files.length) {
          photoInput.value = '';
          syncPhotoBar();
        }
        scheduleRender();
      });
    }

    // Pré-remplissage depuis un événement
    if (presetSelect) {
      presetSelect.addEventListener('change', () => {
        const opt = presetSelect.selectedOptions[0];
        if (!opt || !opt.value) return;
        const setVal = (id, v) => {
          const el = form.querySelector(id);
          if (el && v !== undefined) el.value = v;
        };
        setVal('#p-title', opt.dataset.title || '');
        setVal('#p-date', opt.dataset.date || '');
        setVal('#p-loc', opt.dataset.location || '');
        setVal('#p-qr', opt.dataset.url || '');
        notify('Infos de l’événement chargées ✓', 'success');
        scheduleRender();
      });
    }

    // Écoute instantanée de tous les contrôles (0 ms !)
    form.addEventListener('input', (e) => {
      if (e.target && (e.target.id === 'poster-event-preset' || e.target.id === 'p-ai-idea' || e.target.id === 'p-ai-prompt-out')) return;
      if (e.target === zoomRange && !CSS.supports('accent-color', 'auto')) {
        const pct = ((Number(zoomRange.value) - Number(zoomRange.min)) / (Number(zoomRange.max) - Number(zoomRange.min))) * 100;
        zoomRange.style.setProperty('--progress', `${pct}%`);
      }
      scheduleRender();
    });
    form.addEventListener('change', (e) => {
      if (e.target && (e.target.id === 'poster-event-preset' || e.target.id === 'p-photo' || e.target.id === 'p-gallery-bg')) return;
      scheduleRender();
    });

    // Génération Blob HD + légende WhatsApp (partagés entre Télécharger et Partager)
    const buildPosterAsset = () =>
      new Promise((resolve) => {
        const st = readState();
        const isPng = st.outputFormat === 'png';
        const mime = isPng ? 'image/png' : 'image/jpeg';
        const ext = isPng ? 'png' : 'jpg';
        const fmtTag = st.format === 'story' ? 'statut' : 'carre';
        const filename = `affiche-anem-rabat-${st.template}-${fmtTag}.${ext}`;
        const captionParts = [];
        if (st.title) captionParts.push(`*${st.title}*`);
        const meta = [st.dateText, st.locationText].filter(Boolean).join(' • ');
        if (meta) captionParts.push(meta);
        if (st.showQr && st.qrUrl) captionParts.push(st.qrUrl);
        const caption = captionParts.join('\n') || 'ANEM Rabat';

        canvas.toBlob(
          (blob) => {
            if (!blob) {
              resolve(null);
              return;
            }
            const file =
              typeof File === 'function' ? new File([blob], filename, { type: mime }) : null;
            resolve({ blob, file, filename, mime, st, caption });
          },
          mime,
          isPng ? undefined : 0.93,
        );
      });

    const triggerBlobDownload = (blob, filename) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 4000);
    };

    // Téléchargement HD 100 % client (zéro latence serveur)
    const exportPoster = async () => {
      if (dlBtn) {
        dlBtn.disabled = true;
        dlBtn.textContent = 'Export HD…';
      }
      try {
        const asset = await buildPosterAsset();
        if (!asset) {
          notify("Impossible d'exporter l'affiche.", 'error');
          return;
        }
        triggerBlobDownload(asset.blob, asset.filename);
        notify(`Affiche HD téléchargée (${FORMATS[asset.st.format]?.label || '1080×1080'}) ✓`, 'success', 'Téléchargé');
      } finally {
        if (dlBtn) {
          dlBtn.disabled = false;
          dlBtn.textContent = "Télécharger l'affiche HD";
        }
      }
    };

    // Partage direct sur WhatsApp (feuille de partage native avec image sur mobile, téléchargement + texte copié sur PC)
    const sharePosterWhatsApp = async () => {
      const labelEl = shareBtn ? shareBtn.querySelector('span') : null;
      const origLabel = labelEl ? labelEl.textContent : '';
      if (shareBtn) shareBtn.disabled = true;
      if (labelEl) labelEl.textContent = 'Préparation…';
      try {
        const asset = await buildPosterAsset();
        if (!asset) {
          notify("Impossible de préparer l'affiche à partager.", 'error');
          return;
        }

        const canShareFile =
          Boolean(asset.file) &&
          typeof navigator.share === 'function' &&
          typeof navigator.canShare === 'function' &&
          navigator.canShare({ files: [asset.file] });

        if (canShareFile) {
          try {
            await navigator.share({
              files: [asset.file],
              title: asset.st.title || 'Affiche ANEM Rabat',
              text: asset.caption,
            });
            notify('Affiche prête à envoyer sur WhatsApp ✓', 'success', 'Partage');
            return;
          } catch (err) {
            if (err && err.name === 'AbortError') return;
          }
        }

        // Repli propre sur PC / navigateur sans partage natif de fichier
        triggerBlobDownload(asset.blob, asset.filename);
        let copied = false;
        if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
          try {
            await navigator.clipboard.writeText(asset.caption);
            copied = true;
          } catch {}
        }
        notify(
          copied
            ? "Affiche téléchargée et texte copié ! Glissez l'image dans WhatsApp."
            : "Affiche téléchargée ! Envoyez-la directement dans votre groupe WhatsApp.",
          'success',
          'Prêt pour WhatsApp',
        );
      } finally {
        if (shareBtn) shareBtn.disabled = false;
        if (labelEl) labelEl.textContent = origLabel;
      }
    };

    form.addEventListener('submit', (e) => {
      e.preventDefault();
      exportPoster();
    });

    if (shareBtn) {
      shareBtn.addEventListener('click', () => {
        sharePosterWhatsApp();
      });
    }

    if (zoomBtn) {
      zoomBtn.addEventListener('click', () => {
        canvas.toBlob((blob) => {
          if (!blob) return;
          const url = URL.createObjectURL(blob);
          const fake = document.createElement('button');
          fake.type = 'button';
          fake.dataset.lightboxSrc = url;
          fake.dataset.lightboxType = 'image';
          fake.dataset.lightboxCaption = `Aperçu HD — ${form.querySelector('#p-title')?.value || 'ANEM Rabat'}`;
          fake.style.display = 'none';
          document.body.appendChild(fake);
          fake.click();
          fake.remove();
          window.setTimeout(() => URL.revokeObjectURL(url), 60000);
        }, 'image/jpeg', 0.92);
      });
    }

    // Outils IA 100 % gratuits (texte & prompt visuel — zéro génération d'image payante)
    const callAiAssist = async (mode, triggerBtn) => {
      const st = readState();
      const pal = PALETTES[st.palette] || PALETTES.anem;
      const csrf = form.querySelector('input[name="csrf_token"]')?.value || '';
      const fd = new FormData();
      fd.append('csrf_token', csrf);
      fd.append('mode', mode);
      fd.append('idea', (aiIdeaInput?.value || '').trim());
      fd.append('title', st.title);
      fd.append('date_text', st.dateText);
      fd.append('location_text', st.locationText);
      fd.append('body_text', st.body);
      fd.append('poster_format', st.format);
      fd.append('palette_label', pal.label);

      const origText = triggerBtn ? triggerBtn.textContent : '';
      if (triggerBtn) {
        triggerBtn.disabled = true;
        triggerBtn.classList.add('is-busy');
        triggerBtn.textContent = mode === 'prompt' ? 'Création du prompt…' : 'Rédaction IA…';
      }
      try {
        const res = await fetch('/admin/affiches/ai-assist', {
          method: 'POST',
          body: fd,
          credentials: 'same-origin',
        });
        if (!res.ok) throw new Error('Service momentanément indisponible.');
        const data = await res.json();
        if (mode === 'copy') {
          const setVal = (id, v) => {
            const el = form.querySelector(id);
            if (el && typeof v === 'string' && v.trim()) el.value = v.trim();
          };
          setVal('#p-sub', data.subtitle);
          setVal('#p-badge', data.badge);
          setVal('#p-title', data.title);
          setVal('#p-body', data.body);
          scheduleRender();
          notify('Textes mis à jour — vous pouvez tout ajuster librement ✓', 'success', 'Aide IA');
        } else if (data.prompt && aiPromptOut && aiPromptBox) {
          aiPromptOut.value = data.prompt;
          aiPromptBox.hidden = false;
          aiPromptOut.focus();
          aiPromptOut.select();
          notify('Prompt prêt ! Copiez-le dans Gemini, ChatGPT ou Canva puis importez l’image.', 'success', 'Prompt IA');
        }
      } catch (err) {
        notify(err?.message || 'Erreur lors de la demande.', 'error');
      } finally {
        if (triggerBtn) {
          triggerBtn.disabled = false;
          triggerBtn.classList.remove('is-busy');
          triggerBtn.textContent = origText;
        }
      }
    };

    if (aiCopyBtn) {
      aiCopyBtn.addEventListener('click', () => callAiAssist('copy', aiCopyBtn));
    }
    if (aiPromptBtn) {
      aiPromptBtn.addEventListener('click', () => callAiAssist('prompt', aiPromptBtn));
    }
    if (aiPromptCopyBtn && aiPromptOut) {
      aiPromptCopyBtn.addEventListener('click', async () => {
        const text = aiPromptOut.value.trim();
        if (!text) return;
        try {
          await navigator.clipboard.writeText(text);
        } catch {
          aiPromptOut.select();
          try { document.execCommand('copy'); } catch {}
        }
        const orig = aiPromptCopyBtn.textContent;
        aiPromptCopyBtn.textContent = 'Copié ✓';
        notify('Prompt copié — collez-le dans Gemini / ChatGPT / Ideogram gratuit.', 'success', 'Copié');
        window.setTimeout(() => { aiPromptCopyBtn.textContent = orig; }, 1800);
      });
    }

    // Nettoyage blob URL
    window.addEventListener('pagehide', () => {
      if (uploadedObjUrl) URL.revokeObjectURL(uploadedObjUrl);
    }, { once: true });

    // Premier rendu immédiat + re-rendu net dès que les polices Google Fonts sont prêtes
    renderNow();
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => scheduleRender());
    }
  }

  window.ANEMPosterStudio = { mount };
})();
