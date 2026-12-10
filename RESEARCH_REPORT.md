# Gym Website Research Report

Research date: December 2026. Screenshots saved in `gym/research/` (01-22).

## Sites researched (20)

Public gym / boutique sites:
1. Barry's (barrys.com) - red + black, "FIND A STUDIO", "BOOK YOUR FIRST CLASS"
2. Equinox (equinox.com) - luxury black, "LOCK IN YOUR 2026 RATE", "$0 initiation"
3. Iron Religion Gym - dark + red, eagle logo, hardcore bodybuilding
4. Ethos Athletic Club - "Born From Resolve", monochrome, minimal nav
5. Prime Boxing USA - yellow accent, "BOXING FOR EVERYONE", "FREE CLASS" CTA
6. Alchemy 365 - blue accent, "VISITING? DROP IN", "3 FOR" offer
7. Buda Fitness & Performance - "Premium personal training in South Austin", dual CTAs
8. Grotto Climbing & Yoga - parallax, "San Diego's premier indoor climbing gym"
9. Gold's Gym - "STRONGER STARTS HERE", JOIN NOW, find a club
10. Planet Fitness - "COME AS YOU ARE. LEAVE A LITTLE STRONGER.", location search, membership cards
11. Gymbox - "NOTHIN' LIKE IT", "PAY JUST £10 UNTIL 2027", playful cookie copy
12. Remedy Place - black + red, "Make self-care the new way the world connects", day pass CTA

Gym management software landing pages:
13. PushPress - "All-in-One Gym Management Software", dashboard mockups, mobile check-in
14. Mindbody - "Built to run your business", booking/retention
15. Wodify - "The powerhouse platform for fitness founders"
16. Zen Planner - "Less admin. More coaching. Stronger community."
17. Glofox - "All-in-one software to grow your gym or studio"
18. Gymdesk - martial arts focus, belt/rank tracking
19. TeamUp - calendar-first scheduling
20. (Barry's studio page) - "HELL WEEK", booking flow

## Common patterns seen

Public gym sites:
- Dark background + one strong accent color (red, yellow, blue, gold).
- Bold display font for hero headline (often all caps).
- Full-bleed photo or video hero with a single clear CTA ("Join Now", "Book", "Find a Club").
- Location search / "Find a gym near me" as primary action for multi-site brands.
- Membership pricing cards with "Best Value" badge.
- Sticky "Join Now" button in header.
- Playful or brand-voice microcopy (Gymbox cookie banner).
- Minimal navigation; hamburger menu on mobile.
- Cookie consent banner at bottom.

Software landing pages:
- Hero with one promise + "Book a demo" / "Start free" CTA.
- Dashboard mockups showing real product (PushPress shows "My Day", "At-Risk Members", mobile app).
- Feature grids: scheduling, billing, check-in, member app, reporting.
- Testimonials / founder quotes.
- Pricing tiers.

## What our app (Fit Nation) already has

- Black + crimson theme, Anton display font, sidebar nav, mobile drawer.
- Interactive 3D background (particles, icosahedron, ring) + cursor glow.
- Dashboard with stats, charts (7-day), follow-ups due, today attendance.
- Members: search/filter, export/import CSV, renew, deactivate, notes, billing balance.
- Leads CRM: status, priority, source, follow-up, timeline, convert.
- Payments + printable receipts.
- Attendance with check-in/out and date filter.
- Appointments scheduling (new).
- Trainers create/deactivate.
- Customer portal (membership, payments, attendance).
- Notifications, audit log, roles (owner/staff), settings.
- Reports (revenue by month, plan/fee distribution).

## Gaps vs top platforms

High impact (not yet built):
1. Class scheduling, bookings, waitlists.
2. Recurring billing automation + failed payment retries (dunning).
3. Digital waivers / e-sign.
4. Member self-service (freeze, update card, book classes).
5. Branded member app / mobile-first portal.
6. Workout/program tracking + leaderboards.
7. Trainer profiles, scheduling, payroll.
8. Events/workshops + credit packs.
9. Marketing (email/SMS campaigns, automation).
10. Access control / kiosk mode.
11. Multi-location support.
12. Deeper analytics (churn, cohorts, trends beyond 6 months).
13. Integrations (payment gateways, WhatsApp, calendar).

Medium (polish):
- Full-bleed imagery / video hero (public site side).
- Location search / "Find a club" (multi-site).
- Membership pricing cards with badges.
- Cookie consent (if public site).
- Playful microcopy.

## Direction assessment

- Visual direction: ALIGNED. Black + crimson, bold Anton caps, sidebar, glow and 3D background match modern dark gym sites (Iron Religion, Remedy Place, Barry's). Our palette and typography are on trend.
- Functional direction: BEHIND on operations. We lack scheduling, recurring billing, waivers, self-service. These matter more for a paid product than visuals.
- Risk: The 3D background and glow are decorative. They are behind content (z-index 0) and respect reduced-motion, so they do not block usability. Keep them subtle.
- Our app is a management dashboard, not a public marketing site. The comparison should focus on software features, not marketing conversion.

## Recommendations (next work)

Priority 1 (core operations):
- Class scheduling + booking + waitlist.
- Recurring billing + dunning (retry failed payments).
- Digital waivers (e-sign on member join).

Priority 2 (member experience):
- Member self-service portal (freeze, update card, book).
- Trainer profiles + scheduling.
- Events/workshops.

Priority 3 (growth):
- Email/SMS marketing + automation.
- Deeper analytics + churn.
- Integrations (WhatsApp, calendar, payment gateway).

Priority 4 (polish):
- Add real gym photography to any public-facing pages.
- Membership pricing cards with "Best Value".
- Kiosk check-in mode.

## Conclusion

We are moving in the right visual direction. The main gap is operational depth. Adding scheduling, recurring billing, and waivers will close most of the gap with top platforms. Our app already covers members, payments, attendance, leads, reports, roles, and now appointments. Continue with scheduling + billing next.