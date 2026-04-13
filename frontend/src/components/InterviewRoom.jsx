import React, { useEffect, useRef, useState } from "react";
import { Mic, MicOff, Loader2 } from "lucide-react";
import { useSpeechRecognition } from "../hooks/useSpeechRecognition";
import { useTTS } from "../hooks/useTTS";
import { api } from "../api/client";
import WaveformVisualizer from "./WaveformVisualizer";

const EXAM_FINISH_MARKER = "[[END_EXAM]]";

export default function InterviewRoom({
  sessionId,
  candidateName,
  interviewMode = "exam",
  initialMessage,
  initialHistory = null,
  onFinish,
}) {
  const initialTsRef = useRef(Date.now());
  const [history, setHistory] = useState(() => {
    if (initialHistory) {
      return initialHistory.map((m, i) => ({
        ...m,
        id: m.id || `${m.role}-${i}-${Date.now()}`,
        ts: m.ts || initialTsRef.current + i,
      }));
    }
    return initialMessage
      ? [
          {
            id: "init",
            role: "ai",
            content: initialMessage,
            ts: initialTsRef.current,
          },
        ]
      : [];
  });
  const [isProcessing, setIsProcessing] = useState(false);
  const [isRealtimeConnected, setIsRealtimeConnected] = useState(false);
  const [isRealtimeConnecting, setIsRealtimeConnecting] = useState(false);
  const [realtimeError, setRealtimeError] = useState("");
  const [realtimePhase, setRealtimePhase] = useState("idle");
  const [examElapsedSec, setExamElapsedSec] = useState(0);

  const pcRef = useRef(null);
  const dcRef = useRef(null);
  const localStreamRef = useRef(null);
  const remoteAudioRef = useRef(null);
  const scrollContainerRef = useRef(null);
  const messagesEndRef = useRef(null);
  const aiSpeakingRef = useRef(false);
  const liveAiTextRef = useRef("");
  const autoRetryAttemptedRef = useRef(false);
  const retryTimeoutRef = useRef(null);
  const autoFinishedRef = useRef(false);
  const isConnectingRef = useRef(false);
  const activeConnectionIdRef = useRef(0);
  const examStartAtRef = useRef(null);
  const forceEndedRef = useRef(false);
  const lastAiResponseCreatedAtRef = useRef(0);
  const lastUserMessageTsRef = useRef(0);
  const seenEventKeysRef = useRef(new Set());
  const metricsRef = useRef({
    total_user_turns: 0,
    one_word_answers: 0,
    avg_user_words: 0,
    long_tangent_answers: 0,
    followup_compliance: 1,
  });
  const turnsRef = useRef([]);

  const looksLikeExamClosure = (text) => {
    const t = (text || "").toLowerCase();
    return (
      /\b(that concludes|this concludes|that wraps up|we are done|we're done|that's all (the )?questions)\b/.test(
        t,
      ) ||
      /\b(review and get back|be in touch soon|thanks for your time)\b/.test(t)
    );
  };

  const extractExamFinishSignal = (text) => {
    const raw = String(text || "").trim();
    if (!raw) return { hasMarker: false, cleanedText: "" };
    const hasMarker = raw.includes(EXAM_FINISH_MARKER);
    const cleanedText = raw.replaceAll(EXAM_FINISH_MARKER, "").trim();
    return { hasMarker, cleanedText };
  };

  const { speak, stop: stopTTS, isSpeaking } = useTTS();

  // Fix #7: Use ref for blankCount to avoid state race conditions on rapid blank submissions
  const blankCountRef = useRef(0);

  // Fix #6: Use a ref flag to indicate if the component is actively mounted and processing
  const isProcessingRef = useRef(false);
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (interviewMode !== "exam") return () => {};
    if (!examStartAtRef.current) examStartAtRef.current = Date.now();

    const tick = () => {
      if (!examStartAtRef.current || autoFinishedRef.current) return;
      const elapsed = Math.floor((Date.now() - examStartAtRef.current) / 1000);
      if (isMountedRef.current) setExamElapsedSec(elapsed);

      if (elapsed >= 360 && !forceEndedRef.current) {
        forceEndedRef.current = true;
        void (async () => {
          setRealtimeError(
            "Interview reached max duration (6 minutes). Finalizing your assessment...",
          );
          await teardownRealtime();
          await endExamAndGenerateReport();
        })();
      }
    };

    tick();
    const intervalId = setInterval(tick, 1000);
    return () => clearInterval(intervalId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [interviewMode, sessionId]);

  const addTurnForMetrics = (role, content) => {
    turnsRef.current.push({ role, content: (content || "").trim() });
    if (role !== "user") return;
    const words = (content || "").trim().split(/\s+/).filter(Boolean);
    const count = words.length;
    metricsRef.current.total_user_turns += 1;
    if (count <= 2) metricsRef.current.one_word_answers += 1;
    if (count >= 60) metricsRef.current.long_tangent_answers += 1;
    const prevAvg = metricsRef.current.avg_user_words;
    const turns = metricsRef.current.total_user_turns;
    metricsRef.current.avg_user_words = Number(
      ((prevAvg * (turns - 1) + count) / turns).toFixed(2),
    );
  };

  const finalizeFollowupCompliance = () => {
    let followups = 0;
    let complied = 0;
    for (let i = 0; i < turnsRef.current.length - 1; i += 1) {
      const t = turnsRef.current[i];
      const n = turnsRef.current[i + 1];
      if (t.role === "ai" && t.content.includes("?")) {
        followups += 1;
        if (
          n.role === "user" &&
          n.content.split(/\s+/).filter(Boolean).length >= 4
        ) {
          complied += 1;
        }
      }
    }
    if (followups === 0) {
      metricsRef.current.followup_compliance = 1;
    } else {
      metricsRef.current.followup_compliance = Number(
        (complied / followups).toFixed(2),
      );
    }
  };

  const rememberEventKey = (key) => {
    if (!key) return false;
    if (seenEventKeysRef.current.has(key)) return true;
    seenEventKeysRef.current.add(key);
    if (seenEventKeysRef.current.size > 2000) {
      // Prevent unbounded growth during long sessions
      const first = seenEventKeysRef.current.values().next().value;
      if (first) seenEventKeysRef.current.delete(first);
    }
    return false;
  };

  const pushHistoryMessage = (message) => {
    setHistory((prev) => {
      const next = [...prev, message];
      next.sort((a, b) => {
        const aTs = a.ts || 0;
        const bTs = b.ts || 0;
        if (aTs !== bTs) return aTs - bTs;
        return String(a.id).localeCompare(String(b.id));
      });
      return next;
    });
  };

  const scrollToConversationBottom = (behavior = "smooth") => {
    const container = scrollContainerRef.current;
    if (!container) return;

    messagesEndRef.current?.scrollIntoView({
      behavior,
      block: "end",
      inline: "nearest",
    });
    container.scrollTo({ top: container.scrollHeight, behavior });
  };

  const endExamAndGenerateReport = async () => {
    if (autoFinishedRef.current) return;
    autoFinishedRef.current = true;
    setRealtimePhase("finishing");
    setIsProcessing(true);
    try {
      finalizeFollowupCompliance();
      await api.completeExam(sessionId, turnsRef.current, metricsRef.current);
      onFinish();
    } catch (err) {
      console.error("Failed to complete exam", err);
      alert(
        "Could not finalize exam assessment. Please retry in a few seconds.",
      );
    } finally {
      if (isMountedRef.current) setIsProcessing(false);
    }
  };

  const clearRetryTimer = () => {
    if (retryTimeoutRef.current) {
      clearTimeout(retryTimeoutRef.current);
      retryTimeoutRef.current = null;
    }
  };

  const closeRealtimeResources = ({ pc, dc, stream, audioEl }) => {
    if (dc) {
      try {
        dc.close();
      } catch {
        // ignore close errors during teardown
      }
    }
    if (pc) {
      try {
        pc.getSenders().forEach((s) => s.track && s.track.stop());
      } catch {
        // ignore sender stop errors during teardown
      }
      try {
        pc.close();
      } catch {
        // ignore close errors during teardown
      }
    }
    if (stream) {
      try {
        stream.getTracks().forEach((t) => t.stop());
      } catch {
        // ignore track stop errors during teardown
      }
    }
    if (audioEl) {
      try {
        audioEl.pause();
        audioEl.srcObject = null;
      } catch {
        // ignore audio detach errors during teardown
      }
    }
  };

  const teardownRealtime = async () => {
    try {
      activeConnectionIdRef.current += 1; // invalidate pending handlers from old connections
      isConnectingRef.current = false;
      clearRetryTimer();
      if (dcRef.current) {
        try {
          dcRef.current.close();
        } catch {
          // ignore close errors during teardown
        }
        dcRef.current = null;
      }
      if (pcRef.current) {
        try {
          pcRef.current.getSenders().forEach((s) => s.track && s.track.stop());
        } catch {
          // ignore sender stop errors during teardown
        }
        try {
          pcRef.current.close();
        } catch {
          // ignore close errors during teardown
        }
        pcRef.current = null;
      }
      if (localStreamRef.current) {
        localStreamRef.current.getTracks().forEach((t) => t.stop());
        localStreamRef.current = null;
      }
      if (remoteAudioRef.current) {
        try {
          remoteAudioRef.current.pause();
          remoteAudioRef.current.srcObject = null;
        } catch {
          // ignore audio detach errors during teardown
        }
        remoteAudioRef.current = null;
      }
    } finally {
      if (isMountedRef.current) {
        setIsRealtimeConnected(false);
        setIsRealtimeConnecting(false);
        if (realtimePhase !== "finishing") setRealtimePhase("idle");
      }
    }
  };

  const connectRealtime = async () => {
    if (
      interviewMode !== "exam" ||
      isRealtimeConnected ||
      isRealtimeConnecting ||
      isConnectingRef.current
    )
      return;

    // Ensure there is only one active realtime pipeline before creating a new one.
    await teardownRealtime();

    isConnectingRef.current = true;
    const connectionId = activeConnectionIdRef.current + 1;
    activeConnectionIdRef.current = connectionId;

    setRealtimeError("");
    setIsRealtimeConnecting(true);
    setRealtimePhase("connecting");

    // Browser microphone capture requires secure context (HTTPS) except localhost.
    if (!window.isSecureContext && window.location.hostname !== "localhost") {
      setRealtimeError(
        "Microphone access requires HTTPS. Please open this app on a secure origin.",
      );
      setIsRealtimeConnecting(false);
      isConnectingRef.current = false;
      return;
    }

    if (!navigator.mediaDevices?.getUserMedia) {
      setRealtimeError(
        "This browser does not support microphone capture. Please use a modern Chrome/Edge browser.",
      );
      setIsRealtimeConnecting(false);
      isConnectingRef.current = false;
      return;
    }

    try {
      const rt = await api.createRealtimeSession(sessionId);
      const token = rt.client_secret;
      const model = rt.model || "gpt-realtime-mini";

      const pc = new RTCPeerConnection();
      let stream = null;
      let audioEl = null;
      let dc = null;
      pcRef.current = pc;

      audioEl = new Audio();
      audioEl.autoplay = true;
      remoteAudioRef.current = audioEl;
      pc.ontrack = (event) => {
        audioEl.srcObject = event.streams[0];
      };

      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      localStreamRef.current = stream;
      stream.getTracks().forEach((track) => pc.addTrack(track, stream));

      dc = pc.createDataChannel("oai-events");
      dcRef.current = dc;

      dc.onmessage = (event) => {
        if (connectionId !== activeConnectionIdRef.current) return;
        try {
          const data = JSON.parse(event.data);

          // If events are flowing, this connection is alive even if a stale failure message appeared earlier.
          if (!isRealtimeConnected) setIsRealtimeConnected(true);
          if (realtimePhase === "idle" || realtimePhase === "retrying") {
            setRealtimePhase("live-listening");
          }
          if (realtimeError) setRealtimeError("");

          const eventKey = [
            data.type,
            data.event_id,
            data.response_id,
            data.item_id,
            data.output_index,
            data.content_index,
            data.transcript,
            data.delta,
          ]
            .filter(Boolean)
            .join("|");

          if (rememberEventKey(eventKey)) return;

          if (data.type === "response.audio_transcript.delta") {
            liveAiTextRef.current = `${liveAiTextRef.current}${data.delta || ""}`;
          }
          if (data.type === "response.audio_transcript.done") {
            const rawText = (
              data.transcript ||
              liveAiTextRef.current ||
              ""
            ).trim();
            liveAiTextRef.current = "";
            const { hasMarker, cleanedText } = extractExamFinishSignal(rawText);
            if (cleanedText) {
              const aiMsgId = `ai-${Date.now()}`;
              const aiTs = Math.max(
                Date.now(),
                (lastUserMessageTsRef.current || 0) + 1,
              );
              pushHistoryMessage({
                id: aiMsgId,
                role: "ai",
                content: cleanedText,
                ts: aiTs,
              });
              addTurnForMetrics("ai", cleanedText);
            }

            if (
              interviewMode === "exam" &&
              !autoFinishedRef.current &&
              turnsRef.current.filter((t) => t.role === "user").length >= 4 &&
              (hasMarker || looksLikeExamClosure(cleanedText || rawText))
            ) {
              void (async () => {
                await teardownRealtime();
                await endExamAndGenerateReport();
              })();
            }
          }
          if (
            data.type ===
            "conversation.item.input_audio_transcription.completed"
          ) {
            const text = (data.transcript || "").trim();
            if (text) {
              const userMsgId = `user-${Date.now()}`;
              let userTs = Date.now();
              if (
                lastAiResponseCreatedAtRef.current &&
                userTs >= lastAiResponseCreatedAtRef.current
              ) {
                userTs = lastAiResponseCreatedAtRef.current - 1;
              }
              userTs = Math.max(
                userTs,
                (lastUserMessageTsRef.current || 0) + 1,
              );
              lastUserMessageTsRef.current = userTs;
              pushHistoryMessage({
                id: userMsgId,
                role: "user",
                content: text,
                ts: userTs,
              });
              addTurnForMetrics("user", text);
            }
          }
          if (data.type === "response.created") {
            aiSpeakingRef.current = true;
            lastAiResponseCreatedAtRef.current = Date.now();
            if (!autoFinishedRef.current) setRealtimePhase("live-speaking");
          }
          if (data.type === "response.done") {
            aiSpeakingRef.current = false;
            if (!autoFinishedRef.current) setRealtimePhase("live-listening");
          }
        } catch (e) {
          console.warn("Realtime event parse failed", e);
        }
      };

      dc.onopen = () => {
        if (connectionId !== activeConnectionIdRef.current) return;
        dc.send(
          JSON.stringify({
            type: "response.create",
            response: {
              modalities: ["audio", "text"],
              instructions: `Start the tutor screening now for ${candidateName}. Begin with a warm greeting and first question.`,
            },
          }),
        );
      };

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      const sdpResp = await fetch(
        `https://api.openai.com/v1/realtime?model=${encodeURIComponent(model)}`,
        {
          method: "POST",
          body: offer.sdp,
          headers: {
            Authorization: `Bearer ${token}`,
            "Content-Type": "application/sdp",
            "OpenAI-Beta": "realtime=v1",
          },
        },
      );

      if (!sdpResp.ok) {
        const errText = await sdpResp.text();
        throw new Error(`Realtime SDP failed: ${errText}`);
      }

      const answerSdp = await sdpResp.text();
      await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });

      if (connectionId !== activeConnectionIdRef.current) {
        closeRealtimeResources({ pc, dc, stream, audioEl });
        return;
      }

      if (isMountedRef.current) {
        setIsRealtimeConnected(true);
        setIsRealtimeConnecting(false);
        setRealtimePhase("live-listening");
        setRealtimeError("");
        autoRetryAttemptedRef.current = false;
        isConnectingRef.current = false;
      }
    } catch (err) {
      console.error("Realtime connect failed", err);

      // Ignore stale failures from older connection attempts.
      if (connectionId !== activeConnectionIdRef.current) return;

      await teardownRealtime();

      if (isMountedRef.current) {
        const micDenied =
          err?.name === "NotAllowedError" ||
          err?.name === "PermissionDeniedError";
        const micNotFound = err?.name === "NotFoundError";
        const micInUse = err?.name === "NotReadableError";

        if (micDenied) {
          setRealtimeError(
            "Microphone permission was denied. Enable mic access in browser site settings and retry.",
          );
          setRealtimePhase("idle");
        } else if (micNotFound) {
          setRealtimeError(
            "No microphone device was detected. Connect a mic and retry.",
          );
          setRealtimePhase("idle");
        } else if (micInUse) {
          setRealtimeError(
            "Microphone is currently busy in another app/tab. Close other audio apps and retry.",
          );
          setRealtimePhase("idle");
        } else {
          const rawMessage = String(err?.message || "");
          const sdpError = rawMessage.replace(/^Realtime SDP failed:\s*/i, "");
          if (!autoRetryAttemptedRef.current) {
            autoRetryAttemptedRef.current = true;
            setRealtimeError(
              sdpError
                ? `Realtime connection failed on first attempt (${sdpError.slice(0, 220)}). Retrying automatically...`
                : "Realtime connection failed on first attempt. Retrying automatically...",
            );
            setRealtimePhase("retrying");
            clearRetryTimer();
            retryTimeoutRef.current = setTimeout(() => {
              if (isMountedRef.current && !isRealtimeConnected) {
                connectRealtime();
              }
            }, 900);
          } else {
            setRealtimeError(
              sdpError
                ? `Realtime voice connection failed: ${sdpError.slice(0, 280)}`
                : "Realtime voice connection failed. You can retry or switch to legacy mode.",
            );
            setRealtimePhase("idle");
          }
        }
        setIsRealtimeConnecting(false);
        isConnectingRef.current = false;
      }
    }
  };

  const handleTranscriptSubmit = async (text) => {
    // Guard against submitting while already processing (Fix #6)
    if (isProcessingRef.current) return;

    let submitText = text.trim();

    if (!submitText) {
      if (blankCountRef.current === 0) {
        blankCountRef.current = 1;
        speak(
          "I didn't quite catch that. Could you please repeat your answer?",
          () => {
            if (isMountedRef.current) startListening();
          },
        );
        return;
      } else {
        submitText =
          "[The user remained completely silent. Move immediately to the next question skipping evaluation.]";
        blankCountRef.current = 0;
      }
    } else {
      blankCountRef.current = 0;
    }

    // Add user message to history — use timestamp-based unique ID (Fix #19)
    const userMsgId = `user-${Date.now()}`;
    if (submitText.startsWith("[")) {
      if (isMountedRef.current)
        pushHistoryMessage({
          id: userMsgId,
          role: "user",
          content: "(No response provided)",
          ts: Date.now(),
        });
    } else {
      if (isMountedRef.current)
        pushHistoryMessage({
          id: userMsgId,
          role: "user",
          content: submitText,
          ts: Date.now(),
        });
    }

    isProcessingRef.current = true;
    if (isMountedRef.current) setIsProcessing(true);

    try {
      const res = await api.respond(sessionId, submitText);

      if (!isMountedRef.current) return; // Component unmounted during await

      const aiMsgId = `ai-${Date.now()}`;
      pushHistoryMessage({
        id: aiMsgId,
        role: "ai",
        content: res.message,
        ts: Date.now(),
      });

      if (res.status === "finished") {
        speak(res.message, () => {
          if (isMountedRef.current) onFinish();
        });
      } else {
        speak(res.message, () => {
          if (!isMountedRef.current) return;
          setTimeout(() => {
            if (isMountedRef.current) startListening();
          }, 500);
        });
      }
    } catch (err) {
      console.error("Failed to respond", err);
      if (isMountedRef.current) {
        alert(
          "The AI Screener encountered a connection error. This is often caused by Groq API Free-Tier Rate Limits (Too Many Requests / Minute) or backend server restarts. Please wait 60 seconds and refresh the page to start a new session.",
        );
      }
    } finally {
      isProcessingRef.current = false;
      if (isMountedRef.current) setIsProcessing(false);
    }
  };

  const { isListening, transcript, startListening, toggleListening } =
    useSpeechRecognition({
      onTranscriptSubmit: handleTranscriptSubmit,
    });

  // Legacy mode: Speak initial message on mount
  useEffect(() => {
    if (interviewMode === "exam") return () => {};
    if (initialMessage) {
      speak(initialMessage, () => {
        if (isMountedRef.current) startListening();
      });
    }
    return () => stopTTS();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [interviewMode]);

  useEffect(() => {
    if (interviewMode !== "exam") return () => {};
    autoFinishedRef.current = false;
    forceEndedRef.current = false;
    examStartAtRef.current = Date.now();
    setExamElapsedSec(0);
    lastAiResponseCreatedAtRef.current = 0;
    lastUserMessageTsRef.current = 0;
    seenEventKeysRef.current.clear();
    connectRealtime();
    return () => {
      clearRetryTimer();
      teardownRealtime();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [interviewMode, sessionId]);

  useEffect(() => {
    const hasLiveTranscript = Boolean((transcript || "").trim());
    const behavior = hasLiveTranscript ? "auto" : "smooth";

    const rafId = requestAnimationFrame(() => {
      scrollToConversationBottom(behavior);
      setTimeout(() => scrollToConversationBottom("auto"), 0);
    });

    return () => cancelAnimationFrame(rafId);
  }, [history, transcript, isProcessing, realtimePhase, isSpeaking]);

  const realtimeStatusText =
    realtimePhase === "connecting"
      ? "Connecting"
      : realtimePhase === "retrying"
        ? "Retrying"
        : realtimePhase === "live-speaking"
          ? "AI Speaking"
          : realtimePhase === "live-listening"
            ? "Listening"
            : realtimePhase === "finishing"
              ? "Finishing"
              : "Idle";

  const formatTimer = (sec) => {
    const mins = Math.floor(sec / 60)
      .toString()
      .padStart(2, "0");
    const secs = Math.floor(sec % 60)
      .toString()
      .padStart(2, "0");
    return `${mins}:${secs}`;
  };

  const showFiveMinutePrompt =
    interviewMode === "exam" &&
    examElapsedSec >= 300 &&
    examElapsedSec < 360 &&
    !autoFinishedRef.current;

  const isLiveListening =
    interviewMode === "exam" && realtimePhase === "live-listening";
  const isLiveSpeaking =
    interviewMode === "exam" && realtimePhase === "live-speaking";
  const showMicAura =
    interviewMode === "exam" &&
    (isRealtimeConnected ||
      isRealtimeConnecting ||
      isLiveListening ||
      isLiveSpeaking);

  return (
    <div className="flex flex-col min-h-screen bg-[#e0ccb8] text-white font-sans selection:bg-black selection:text-white pb-4 md:pb-8">
      <header className="p-6 md:px-12 flex items-center justify-between">
        <div className="flex items-center gap-3">
          <div className="w-2.5 h-2.5 rounded-full bg-red-400 animate-pulse shadow-[0_0_10px_2px_rgba(248,113,113,0.5)]"></div>
          <span className="font-bold tracking-widest text-[#1a0f0a] uppercase text-xs">
            Live Interview • {candidateName}
          </span>
        </div>
        <div className="text-xs text-[#1a0f0a]/50 font-bold tracking-widest uppercase">
          ID: {sessionId?.substring(0, 8) || "TEST"}...
        </div>
        {interviewMode === "exam" && (
          <div className="text-xs text-[#1a0f0a] font-bold tracking-widest uppercase">
            Timer {formatTimer(examElapsedSec)} / 06:00
          </div>
        )}
      </header>

      <main className="flex-1 flex flex-col items-center justify-center px-3 md:px-6 w-full max-w-screen-2xl mx-auto h-[calc(100vh-86px)]">
        <div className="w-full h-full bg-[#1a0f0a] rounded-[3rem] border border-white/5 shadow-2xl relative overflow-hidden flex flex-col items-center">
          {/* Orbital decorative rings */}
          <svg
            className="absolute inset-0 w-full h-full pointer-events-none opacity-20 mix-blend-overlay"
            preserveAspectRatio="xMidYMid slice"
            xmlns="http://www.w3.org/2000/svg"
          >
            <ellipse
              cx="80%"
              cy="20%"
              rx="50%"
              ry="100%"
              fill="none"
              stroke="#fff"
              strokeWidth="1"
            />
            <ellipse
              cx="-10%"
              cy="80%"
              rx="60%"
              ry="80%"
              fill="none"
              stroke="#fff"
              strokeWidth="1"
            />
          </svg>

          <div className="w-full max-w-5xl flex-1 min-h-0 flex flex-col relative z-10 px-6 md:px-10 pt-4 md:pt-6 pb-6">
            {interviewMode === "exam" && (
              <div className="mb-3 flex justify-between items-center gap-3">
                <div className="inline-flex items-center gap-2 px-3 py-1.5 rounded-full bg-white/5 border border-white/10">
                  <span
                    className={`w-2 h-2 rounded-full ${
                      isLiveSpeaking
                        ? "bg-[#f5cca8]"
                        : isLiveListening
                          ? "bg-emerald-300"
                          : "bg-white/40"
                    } ${
                      isRealtimeConnected || isRealtimeConnecting
                        ? "animate-pulse"
                        : ""
                    }`}
                  />
                  <span className="text-[10px] tracking-widest uppercase font-bold text-white/80">
                    {realtimeStatusText}
                  </span>
                </div>
                <div className="hidden md:flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-white/5 border border-white/10">
                  <span
                    className={`w-1.5 h-3 rounded-full ${
                      isLiveSpeaking
                        ? "bg-[#f5cca8] animate-pulse"
                        : "bg-white/20"
                    }`}
                  />
                  <span
                    className={`w-1.5 h-4 rounded-full ${
                      isLiveListening
                        ? "bg-emerald-300 animate-pulse"
                        : "bg-white/20"
                    }`}
                  />
                  <span
                    className={`w-1.5 h-2 rounded-full ${
                      isRealtimeConnecting
                        ? "bg-[#b45309] animate-pulse"
                        : "bg-white/20"
                    }`}
                  />
                </div>
              </div>
            )}

            <div
              ref={scrollContainerRef}
              className="mt-2 space-y-6 flex-1 min-h-0 overflow-y-auto pb-4 custom-scrollbar pr-2 md:pr-4"
            >
              {history.map((msg) => (
                <div
                  key={`msg-${msg.id}`}
                  className={`flex flex-col ${msg.role === "ai" ? "items-start" : "items-end"}`}
                >
                  <span className="text-[10px] text-white/40 mb-2 font-bold tracking-widest uppercase select-none">
                    {msg.role === "ai" ? "Screener" : candidateName}
                  </span>
                  <div
                    className={`px-6 py-5 rounded-[2rem] max-w-[85%] text-sm md:text-base font-medium shadow-xl ${
                      msg.role === "ai"
                        ? "bg-white/5 text-white rounded-bl-sm border border-white/10"
                        : "bg-[#b45309] text-[#1a0f0a] rounded-br-sm"
                    }`}
                  >
                    {msg.content}
                  </div>
                </div>
              ))}

              {isSpeaking && (
                <div
                  key="state-speaking"
                  className="flex items-center justify-start mt-6 pl-4"
                >
                  <WaveformVisualizer isActive={true} color="bg-[#f5cca8]" />
                </div>
              )}

              {(isListening || transcript) && !isProcessing && (
                <div
                  key="state-listening"
                  className="flex flex-col items-end mt-4"
                >
                  <div className="max-w-[85%] text-right text-[#f5cca8] px-6 py-5 bg-[#b45309]/10 border border-[#b45309]/20 rounded-[2rem] rounded-br-sm italic font-medium text-sm md:text-base">
                    {transcript || "Listening..."}
                    <span className="animate-pulse">_</span>
                  </div>
                  <div className="pr-4 pt-4">
                    <WaveformVisualizer
                      isActive={isListening && transcript.length > 0}
                      color="bg-[#b45309]"
                    />
                  </div>
                </div>
              )}

              {isProcessing && (
                <div
                  key="state-processing"
                  className="flex items-center justify-center py-8"
                >
                  <Loader2 className="w-8 h-8 text-[#b45309] animate-spin" />
                </div>
              )}

              {interviewMode === "exam" && realtimeError && (
                <div className="text-red-300 bg-red-500/10 border border-red-500/30 rounded-2xl px-4 py-3 text-sm">
                  {realtimeError}
                </div>
              )}

              {showFiveMinutePrompt && (
                <div className="text-amber-200 bg-amber-500/10 border border-amber-500/30 rounded-2xl px-4 py-3 text-sm">
                  5 minutes reached. You can end this test now using the Finish
                  Exam button. It will auto-end at 6 minutes.
                </div>
              )}

              <div ref={messagesEndRef} className="h-px" />
            </div>
          </div>

          {/* Controls */}
          <div className="w-full bg-[#1a0f0a]/95 backdrop-blur-sm flex flex-col items-center justify-center pb-10 pt-6 border-t border-white/5 relative z-10">
            <div className="relative mt-1">
              {showMicAura && (
                <>
                  <span
                    className={`absolute -inset-5 rounded-full border ${
                      isLiveSpeaking
                        ? "border-[#f5cca8]/60"
                        : "border-emerald-300/45"
                    } animate-ping`}
                  />
                  <span
                    className={`absolute -inset-2 rounded-full border ${
                      isLiveSpeaking
                        ? "border-[#f5cca8]/40"
                        : "border-emerald-300/30"
                    } animate-pulse`}
                  />
                </>
              )}
              <button
                onClick={toggleListening}
                disabled={
                  interviewMode === "exam" || isSpeaking || isProcessing
                }
                className={`relative w-24 h-24 rounded-full transition-all flex items-center justify-center border-4 ${
                  interviewMode === "exam"
                    ? isLiveSpeaking
                      ? "bg-[#b45309] text-[#1a0f0a] border-[#f5cca8] shadow-[0_0_50px_rgba(245,204,168,0.35)]"
                      : isLiveListening
                        ? "bg-emerald-300 text-[#08210f] border-emerald-200 shadow-[0_0_50px_rgba(110,231,183,0.3)]"
                        : "bg-white/90 text-[#1a0f0a] border-white/20"
                    : isListening
                      ? "bg-red-500 hover:bg-red-600 text-white border-red-400 shadow-[0_0_40px_rgba(239,68,68,0.4)]"
                      : "bg-white hover:bg-white/90 text-[#1a0f0a] grayscale hover:grayscale-0 border-white/10 shadow-[0_0_40px_rgba(255,255,255,0.05)]"
                } disabled:opacity-50 disabled:grayscale disabled:cursor-not-allowed group`}
              >
                {interviewMode === "exam" ? (
                  <Mic
                    className={`w-10 h-10 ${
                      isRealtimeConnecting || isLiveListening || isLiveSpeaking
                        ? "animate-pulse"
                        : ""
                    }`}
                  />
                ) : isListening ? (
                  <Mic className="w-10 h-10 animate-pulse" />
                ) : (
                  <MicOff className="w-10 h-10 group-hover:scale-110 transition-transform" />
                )}
              </button>
            </div>
            {/* Fix #15: Timer label now matches the actual 3-second silence timer in the hook */}
            <p className="mt-6 text-[10px] tracking-widest font-bold uppercase text-white/50 text-center max-w-sm">
              {interviewMode === "exam"
                ? isRealtimeConnecting
                  ? "Connecting realtime voice engine..."
                  : isRealtimeConnected
                    ? "Live exam mode active. Speak naturally; AI responds in real time."
                    : "Realtime unavailable. Retry connection or use fallback mode."
                : isListening
                  ? "Speak naturally. Pausing for 3 seconds will auto-submit (Max 2 mins)."
                  : "Microphone is currently disabled"}
            </p>

            {interviewMode === "exam" && (
              <div className="mt-4 flex gap-3">
                <button
                  onClick={connectRealtime}
                  disabled={
                    isRealtimeConnected || isRealtimeConnecting || isProcessing
                  }
                  className="px-5 py-2 rounded-full bg-white/10 hover:bg-white/20 text-white text-[10px] tracking-widest uppercase font-bold disabled:opacity-50"
                >
                  Retry Realtime
                </button>
                <button
                  onClick={async () => {
                    await teardownRealtime();
                    await endExamAndGenerateReport();
                  }}
                  disabled={isProcessing}
                  className="px-5 py-2 rounded-full bg-[#b45309] hover:bg-[#d97706] text-[#1a0f0a] text-[10px] tracking-widest uppercase font-bold disabled:opacity-50"
                >
                  Finish Exam
                </button>
              </div>
            )}
          </div>
        </div>
      </main>
    </div>
  );
}
