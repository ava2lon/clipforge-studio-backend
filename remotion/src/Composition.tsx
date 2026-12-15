import React from "react";
import {
  AbsoluteFill,
  Composition,
  OffthreadVideo,
  Img,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
  interpolate,
  Sequence,
} from "remotion";

type Caption = { start: number; end: number; text: string };
type CaptionStyle = "karaoke" | "bold" | "minimal";
type CaptionPosition = "top" | "center" | "bottom";
type BrandTemplate = "classic" | "creator" | "clean" | "neon";
type FocusKeyframe = { time: number; x: number; y: number };
type BrollOverlay = {
  src: string;
  startSeconds: number;
  durationSeconds: number;
  sourceStartSeconds?: number;
  volume?: number;
  mediaType?: "video" | "image";
};
type ZoomSegment = { start: number; end: number; scale: number; reason?: string };
type Callout = { start: number; end: number; text: string };
type BrandCard = { text: string; durationSeconds: number } | null;
type ClipForgeProps = {
  durationSeconds: number;
  captions: Caption[];
  aspectRatio: "9:16" | "1:1" | "16:9";
  focusKeyframes: FocusKeyframe[];
  sourceWidth: number;
  sourceHeight: number;
  captionStyle: CaptionStyle;
  captionPosition: CaptionPosition;
  transition: "none" | "fade";
  transitionDurationSeconds: number;
  brollOverlays: BrollOverlay[];
  brandTemplate: BrandTemplate;
  brandPrimaryColor: string;
  brandAccentColor: string;
  brandFontFamily: "Arial" | "Inter" | "Georgia" | "Verdana" | "Impact";
  brandLogoSrc: string | null;
  outputFps?: number;
  captionFontScale?: number;
  captionTextColor?: string | null;
  captionBackgroundColor?: string | null;
  zoomSegments?: ZoomSegment[];
  callouts?: Callout[];
  introCard?: BrandCard;
  outroCard?: BrandCard;
};

const clamp = (value: number, min: number, max: number) =>
  Math.min(max, Math.max(min, value));

const focusAt = (keyframes: FocusKeyframe[], seconds: number) => {
  if (!keyframes.length) return { x: 0.5, y: 0.5 };
  if (seconds <= keyframes[0].time) return keyframes[0];
  const last = keyframes[keyframes.length - 1];
  if (seconds >= last.time) return last;
  for (let index = 1; index < keyframes.length; index += 1) {
    const right = keyframes[index];
    if (seconds <= right.time) {
      const left = keyframes[index - 1];
      const span = Math.max(0.001, right.time - left.time);
      const progress = (seconds - left.time) / span;
      return {
        x: left.x + (right.x - left.x) * progress,
        y: left.y + (right.y - left.y) * progress,
      };
    }
  }
  return { x: 0.5, y: 0.5 };
};

const cropPosition = (
  focus: { x: number; y: number },
  sourceWidth: number,
  sourceHeight: number,
  outputWidth: number,
  outputHeight: number,
) => {
  if (sourceWidth <= 0 || sourceHeight <= 0) return "50% 50%";
  const sourceAspect = sourceWidth / sourceHeight;
  const outputAspect = outputWidth / outputHeight;
  let x = 50;
  let y = 50;
  if (sourceAspect > outputAspect + 0.001) {
    x = clamp(
      ((focus.x * sourceAspect - outputAspect / 2) / (sourceAspect - outputAspect)) * 100,
      0,
      100,
    );
  } else if (sourceAspect < outputAspect - 0.001) {
    const overflowRatio = outputAspect / sourceAspect;
    y = clamp(
      ((focus.y * overflowRatio - 0.5) / (overflowRatio - 1)) * 100,
      0,
      100,
    );
  }
  return `${x}% ${y}%`;
};

const zoomScaleAt = (segments: ZoomSegment[] | undefined, seconds: number): number => {
  if (!segments?.length) return 1;
  const ramp = 0.3;
  for (const segment of segments) {
    if (seconds >= segment.start - ramp && seconds <= segment.end + ramp) {
      const inScale = Math.min(1, Math.max(0, (seconds - (segment.start - ramp)) / ramp));
      const outScale = Math.min(1, Math.max(0, (segment.end + ramp - seconds) / ramp));
      const factor = Math.min(inScale, outScale, 1);
      return 1 + (segment.scale - 1) * factor;
    }
  }
  return 1;
};

const CalloutLayer: React.FC<{
  callouts: Callout[];
  brandAccentColor: string;
  brandPrimaryColor: string;
  brandFontFamily: string;
}> = ({ callouts, brandAccentColor, brandPrimaryColor, brandFontFamily }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const seconds = frame / fps;
  const active = (callouts || []).filter((c) => seconds >= c.start && seconds < c.end);
  if (!active.length) return null;
  return (
    <>
      {active.map((callout, index) => (
        <div key={index} style={{
          position: "absolute", left: "5%", bottom: "20%", maxWidth: "72%",
          backgroundColor: brandPrimaryColor, opacity: 0.82,
          borderLeft: `6px solid ${brandAccentColor}`, borderRadius: 10,
          padding: "14px 18px", fontFamily: brandFontFamily + ", sans-serif",
        }}>
          <span style={{ color: "#FFFFFF", fontSize: 34, fontWeight: 700, lineHeight: 1.25 }}>{callout.text}</span>
        </div>
      ))}
    </>
  );
};

const BrandCardLayer: React.FC<{
  card: BrandCard;
  atEnd: boolean;
  durationSeconds: number;
  brandPrimaryColor: string;
  brandAccentColor: string;
  brandFontFamily: string;
  brandLogoSrc: string | null;
}> = ({ card, atEnd, durationSeconds, brandPrimaryColor, brandAccentColor, brandFontFamily, brandLogoSrc }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const seconds = frame / fps;
  if (!card || card.durationSeconds <= 0) return null;
  const start = atEnd ? durationSeconds - card.durationSeconds : 0;
  if (seconds < start || seconds >= start + card.durationSeconds) return null;
  const local = seconds - start;
  const fade = clamp(Math.min(local, card.durationSeconds - local) / 0.3, 0, 1);
  return (
    <div style={{
      position: "absolute", inset: 0, backgroundColor: brandPrimaryColor, opacity: fade,
      display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center",
      padding: "8%", textAlign: "center", fontFamily: brandFontFamily + ", sans-serif",
    }}>
      {brandLogoSrc ? <Img src={staticFile(brandLogoSrc)} style={{ width: "34%", maxHeight: "30%", objectFit: "contain", marginBottom: 28 }} /> : null}
      <div style={{ color: brandAccentColor, fontSize: 56, fontWeight: 800, lineHeight: 1.2 }}>{card.text}</div>
    </div>
  );
};

const CaptionOverlay: React.FC<{
  captions: Caption[];
  style: CaptionStyle;
  position: CaptionPosition;
  aspectRatio: "9:16" | "1:1" | "16:9";
  fontScale?: number;
  textColor?: string | null;
  backgroundColor?: string | null;
  brandTemplate: BrandTemplate;
  brandAccentColor: string;
  brandFontFamily: string;
}> = ({ captions, style, position, aspectRatio, fontScale, textColor, backgroundColor, brandTemplate, brandAccentColor, brandFontFamily }) => {
  const frame = useCurrentFrame();
  const { fps, height } = useVideoConfig();
  const seconds = frame / fps;
  const activeIndex = captions.findIndex((caption) => seconds >= caption.start && seconds < caption.end);
  if (activeIndex < 0) return null;

  const groups: Caption[][] = [];
  for (const caption of captions) {
    const current = groups[groups.length - 1];
    const previous = current?.[current.length - 1];
    const gap = previous ? caption.start - previous.end : 0;
    const punctuationBreak = previous && /[.!?]$/.test(previous.text.trim());
    if (!current || current.length >= 4 || gap > 0.48 || punctuationBreak) groups.push([caption]);
    else current.push(caption);
  }
  const activeWord = captions[activeIndex];
  const activeGroup = groups.find((group) => group.includes(activeWord)) || [activeWord];
  const progress = Math.max(0, Math.min(1, (seconds - activeWord.start) / Math.max(0.04, activeWord.end - activeWord.start)));
  const pop = 1 + Math.sin(Math.min(1, progress * 3) * Math.PI) * 0.09;
  const isTop = position === "top";
  const isBottom = position === "bottom";
  const y = isTop ? Math.round(height * 0.12) : Math.round(height * 0.5);
  const bottomOffset = aspectRatio === "16:9" ? 0.08 : aspectRatio === "1:1" ? 0.10 : 0.15;
  const templateAccent: Record<BrandTemplate, string> = {
    classic: "#FDE047",
    creator: "#22D3EE",
    clean: "#FFFFFF",
    neon: "#F0ABFC",
  };
  const activeAccent = brandAccentColor || templateAccent[brandTemplate] || templateAccent.classic;
  const defaultPalette = style === "karaoke"
    ? { active: activeAccent, inactive: "#FFFFFF", background: "rgba(0,0,0,0.58)" }
    : style === "bold"
      ? { active: activeAccent, inactive: "#FFFFFF", background: "rgba(0,0,0,0.68)" }
      : { active: activeAccent, inactive: "#FFFFFF", background: "transparent" };
  const palette = {
    active: defaultPalette.active,
    inactive: textColor || defaultPalette.inactive,
    background: backgroundColor === undefined || backgroundColor === null
      ? defaultPalette.background
      : backgroundColor,
  };
  const scale = fontScale && fontScale > 0 ? fontScale : 1;
  // Phase 15: RTL scripts (Arabic/Hebrew ranges) render right-to-left with
  // no letter-spacing (spacing would break script joining).
  const rtlGroup = /[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]/.test(activeGroup.map((w) => w.text).join(" "));

  return (
    <div style={{
      position: "absolute", left: "6%", right: "6%",
      top: isTop || position === "center" ? y : undefined,
      bottom: isBottom ? Math.round(height * bottomOffset) : undefined,
      transform: position === "center" ? "translateY(-50%)" : undefined,
      display: "flex", justifyContent: "center", flexWrap: "wrap",
      gap: "0.22em", textAlign: "center", direction: rtlGroup ? "rtl" : "ltr", unicodeBidi: "plaintext",
      fontFamily: brandFontFamily + ", sans-serif", fontSize: `calc(clamp(30px, 5.4vw, 68px) * ${scale})`,
      fontWeight: 900, lineHeight: 1.16,
      letterSpacing: rtlGroup ? "0em" : (style === "minimal" ? "0.01em" : "-0.025em"),
      color: "#fff", textShadow: "0 3px 14px rgba(0,0,0,0.95)",
      background: palette.background, borderRadius: style === "minimal" ? 0 : 16,
      padding: style === "minimal" ? "8px 4px" : "14px 20px",
    }}>
      {activeGroup.map((word, index) => {
        const isActive = word === activeWord;
        return <span key={word.start + "-" + index} style={{
          color: isActive ? palette.active : palette.inactive,
          display: "inline-block",
          transform: isActive ? `scale(${pop})` : "scale(1)",
          WebkitTextStroke: style === "minimal" ? "0.5px rgba(0,0,0,0.8)" : undefined,
        }}>{word.text}</span>;
      })}
    </div>
  );
};


const BrollOverlayLayer: React.FC<{ overlays: BrollOverlay[] }> = ({ overlays }) => {
  const { fps, durationInFrames } = useVideoConfig();
  return (
    <>
      {overlays.map((overlay, index) => {
        const from = Math.max(0, Math.round(overlay.startSeconds * fps));
        const remainingFrames = durationInFrames - from;
        if (remainingFrames <= 0) return null;
        const durationInFramesForOverlay = Math.min(
          Math.max(1, Math.round(overlay.durationSeconds * fps)),
          remainingFrames,
        );
        return (
          <Sequence key={overlay.src + "-" + index} from={from} durationInFrames={durationInFramesForOverlay}>
            {overlay.mediaType === "image" ? (
              <Img src={staticFile(overlay.src)} style={{ width: "100%", height: "100%", objectFit: "cover" }} />
            ) : (
              <OffthreadVideo
                src={staticFile(overlay.src)}
                startFrom={Math.max(0, Math.round((overlay.sourceStartSeconds ?? 0) * fps))}
                volume={overlay.volume ?? 0}
                style={{ width: "100%", height: "100%", objectFit: "cover", objectPosition: "50% 50%" }}
              />
            )}
          </Sequence>
        );
      })}
    </>
  );
};

const ClipForgeComposition: React.FC<ClipForgeProps> = ({
  durationSeconds, captions, aspectRatio, focusKeyframes, sourceWidth, sourceHeight, captionStyle, captionPosition,
  captionFontScale, captionTextColor, captionBackgroundColor,
  transition, transitionDurationSeconds, brollOverlays, brandTemplate,
  brandPrimaryColor, brandAccentColor, brandFontFamily, brandLogoSrc,
  zoomSegments, callouts, introCard, outroCard,
}) => {
  const frame = useCurrentFrame();
  const { fps, width, height, durationInFrames } = useVideoConfig();
  const focus = focusAt(focusKeyframes, frame / fps);
  const zoomScale = zoomScaleAt(zoomSegments, frame / fps);
  const objectPosition = cropPosition(focus, sourceWidth, sourceHeight, width, height);
  const fadeFrames = transition === "fade"
    ? Math.min(Math.max(1, Math.round(transitionDurationSeconds * fps)), Math.floor(Math.max(0, durationInFrames - 1) / 2))
    : 0;
  const fadeOutStart = Math.max(0, durationInFrames - 1 - fadeFrames);
  const fadeOpacity = (currentFrame: number) => {
    if (fadeFrames <= 0) return 1;
    const fadeIn = interpolate(currentFrame, [0, fadeFrames], [0, 1], {
      extrapolateLeft: "clamp", extrapolateRight: "clamp",
    });
    const fadeOut = interpolate(currentFrame, [fadeOutStart, Math.max(fadeOutStart + 1, durationInFrames - 1)], [1, 0], {
      extrapolateLeft: "clamp", extrapolateRight: "clamp",
    });
    return Math.min(fadeIn, fadeOut);
  };

  return (
    <AbsoluteFill style={{ backgroundColor: brandPrimaryColor, opacity: fadeOpacity(frame) }}>
      <div style={{ width: "100%", height: "100%", transform: `scale(${zoomScale})` }}>
        <OffthreadVideo
          src={staticFile("clip.mp4")}
          volume={fadeOpacity}
          style={{ width: "100%", height: "100%", objectFit: "cover", objectPosition }}
        />
      </div>
      {brandLogoSrc ? (
        <Img
          src={staticFile(brandLogoSrc)}
          style={{
            position: "absolute",
            top: "4.5%",
            left: "5%",
            width: "16%",
            height: "10%",
            objectFit: "contain",
            objectPosition: "left top",
            filter: "drop-shadow(0 2px 8px rgba(0,0,0,0.65))",
          }}
        />
      ) : null}
      <BrollOverlayLayer overlays={brollOverlays || []} />
      <CalloutLayer callouts={callouts || []} brandAccentColor={brandAccentColor} brandPrimaryColor={brandPrimaryColor} brandFontFamily={brandFontFamily} />
      <BrandCardLayer card={introCard || null} atEnd={false} durationSeconds={durationSeconds} brandPrimaryColor={brandPrimaryColor} brandAccentColor={brandAccentColor} brandFontFamily={brandFontFamily} brandLogoSrc={brandLogoSrc} />
      <BrandCardLayer card={outroCard || null} atEnd={true} durationSeconds={durationSeconds} brandPrimaryColor={brandPrimaryColor} brandAccentColor={brandAccentColor} brandFontFamily={brandFontFamily} brandLogoSrc={brandLogoSrc} />
      <CaptionOverlay captions={captions} style={captionStyle} position={captionPosition} aspectRatio={aspectRatio} fontScale={captionFontScale} textColor={captionTextColor} backgroundColor={captionBackgroundColor} brandTemplate={brandTemplate} brandAccentColor={brandAccentColor} brandFontFamily={brandFontFamily} />
    </AbsoluteFill>
  );
};

export const RemotionRoot: React.FC = () => (
  <Composition<ClipForgeProps>
    id="ClipForge"
    component={ClipForgeComposition}
    durationInFrames={150}
    fps={30}
    width={1080}
    height={1920}
    defaultProps={{ durationSeconds: 5, captions: [], aspectRatio: "9:16", focusKeyframes: [], sourceWidth: 0, sourceHeight: 0, captionStyle: "karaoke", captionPosition: "bottom", transition: "none", transitionDurationSeconds: 0.5, brollOverlays: [], brandTemplate: "classic", brandPrimaryColor: "#080b12", brandAccentColor: "#FDE047", brandFontFamily: "Arial", brandLogoSrc: null, outputFps: 30, captionFontScale: 1, captionTextColor: null, captionBackgroundColor: null, zoomSegments: [], callouts: [], introCard: null, outroCard: null }}
    calculateMetadata={({ props }) => {
      const dimensions = props.aspectRatio === "16:9" ? { width: 1920, height: 1080 }
        : props.aspectRatio === "1:1" ? { width: 1080, height: 1080 }
        : { width: 1080, height: 1920 };
      const fps = Math.min(60, Math.max(12, Math.round(props.outputFps || 30)));
      return {
        ...dimensions,
        fps,
        durationInFrames: Math.max(1, Math.ceil(props.durationSeconds * fps)),
      };
    }}
  />
);
