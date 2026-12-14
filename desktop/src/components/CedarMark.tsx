import React from 'react';

export const CedarMark: React.FC<{ size?: number }> = ({ size = 22 }) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 32 32"
    fill="none"
    xmlns="http://www.w3.org/2000/svg"
    aria-hidden="true"
  >
    <rect
      x="1.5"
      y="1.5"
      width="29"
      height="29"
      rx="7.5"
      fill="var(--bg-inset)"
      stroke="var(--border-strong)"
      strokeWidth="1.2"
    />
    {/* Layered Cedar Canopy / Dual-Page Prism */}
    <path
      d="M16 5.5L23.6 13.4H19.1L23.2 19.2H18.3L21.6 24.2H10.4L13.7 19.2H8.8L12.9 13.4H8.4L16 5.5Z"
      fill="var(--accent-primary)"
    />
    {/* Spine Split Line */}
    <path
      d="M16 7.5V24.2"
      stroke="var(--bg-inset)"
      strokeWidth="1.25"
      strokeLinecap="round"
      opacity="0.55"
    />
    {/* Trunk / Benchmark Anchor */}
    <rect x="14.6" y="24.2" width="2.8" height="3.5" rx="0.9" fill="var(--accent-amber)" />
  </svg>
);

export const DualManualIllustration: React.FC<{ size?: number }> = ({ size = 56 }) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 64 64"
    fill="none"
    xmlns="http://www.w3.org/2000/svg"
    aria-hidden="true"
  >
    <rect
      x="6"
      y="12"
      width="24"
      height="36"
      rx="4"
      fill="var(--bg-surface)"
      stroke="var(--role-old)"
      strokeWidth="1.5"
    />
    <line x1="11" y1="20" x2="24" y2="20" stroke="var(--role-old)" strokeWidth="1.5" strokeLinecap="round" />
    <line x1="11" y1="26" x2="21" y2="26" stroke="var(--border-strong)" strokeWidth="1.5" strokeLinecap="round" />
    <line x1="11" y1="32" x2="25" y2="32" stroke="var(--border-strong)" strokeWidth="1.5" strokeLinecap="round" />

    <rect
      x="34"
      y="16"
      width="24"
      height="36"
      rx="4"
      fill="var(--bg-surface)"
      stroke="var(--accent-primary)"
      strokeWidth="1.6"
    />
    <line x1="39" y1="24" x2="52" y2="24" stroke="var(--accent-primary)" strokeWidth="1.6" strokeLinecap="round" />
    <line x1="39" y1="30" x2="53" y2="30" stroke="var(--accent-amber)" strokeWidth="1.6" strokeLinecap="round" />
    <line x1="39" y1="36" x2="49" y2="36" stroke="var(--border-strong)" strokeWidth="1.5" strokeLinecap="round" />

    <circle cx="32" cy="32" r="7" fill="var(--bg-canvas)" stroke="var(--accent-primary)" strokeWidth="1.5" />
    <path d="M29.5 32H34.5M34.5 32L32.5 30M34.5 32L32.5 34" stroke="var(--accent-primary)" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
  </svg>
);
