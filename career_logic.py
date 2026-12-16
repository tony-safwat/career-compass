"""Deterministic, explainable career matching and assessment helpers.

These functions compare recorded evidence; they do not establish competence,
predict job performance, or make hiring decisions.
"""

from __future__ import annotations

import re


CAREER_PATHS = {
    "frontend developer": {
        "skills": ["JavaScript", "HTML", "CSS", "Accessibility", "React"],
        "next": ["Backend Developer", "UI Engineer"],
        "projects": ["Build an accessible responsive component library."],
    },
    "backend developer": {
        "skills": ["Python", "APIs", "SQL", "Testing", "Security"],
        "next": ["Full-stack Developer", "Platform Engineer"],
        "projects": ["Design and test a small REST API with persistent storage."],
    },
    "data analyst": {
        "skills": ["SQL", "Python", "Statistics", "Data visualization", "Communication"],
        "next": ["Analytics Engineer", "Data Scientist"],
        "projects": ["Analyze a public dataset and document assumptions and limitations."],
    },
    "ai engineer": {
        "skills": ["Python", "Statistics", "Machine learning", "Data preparation", "Evaluation"],
        "next": ["ML Engineer", "Data Scientist"],
        "projects": ["Train a baseline model and report evaluation metrics and failure cases."],
    },
    "cybersecurity analyst": {
        "skills": ["Networking", "Linux", "Threat analysis", "Incident response", "Scripting"],
        "next": ["Security Engineer", "Incident Responder"],
        "projects": ["Write a defensive incident triage playbook for a simulated alert."],
    },
    "product designer": {
        "skills": ["Research", "Interaction design", "Prototyping", "Accessibility", "Figma"],
        "next": ["UX Researcher", "Design Systems Designer"],
        "projects": ["Prototype and test an accessible workflow using feedback from users."],
    },
    "full-stack developer": {
        "skills": ["JavaScript", "Python", "APIs", "SQL", "Testing"],
        "next": ["Backend Developer", "Product Engineer"],
        "projects": ["Build a small full-stack app with tests and a clear setup guide."],
    },
}


def split_skills(value: str | list[str] | None) -> list[str]:
    if isinstance(value, list):
        raw = value
    else:
        raw = re.split(r"[,;\n]", value or "")
    seen = set()
    result = []
    for item in raw:
        item = item.strip()
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            result.append(item)
    return result


def skill_gap(candidate_skills, required_skills):
    candidate = {s.casefold(): s for s in split_skills(candidate_skills)}
    present, partial, missing = [], [], []
    for skill in split_skills(required_skills):
        key = skill.casefold()
        if key in candidate:
            present.append(skill)
        elif any(
            len(key) >= 4 and len(candidate_key) >= 4
            and (key in candidate_key or candidate_key in key)
            for candidate_key in candidate
        ):
            partial.append(skill)
        else:
            missing.append(skill)
    return {
        "demonstrated": present,
        "partial": partial,
        "missing": missing,
        "priority": missing[:3],
        "note": "“Demonstrated” means exact profile text only. Related text is a possible overlap for human review; all profile skills are self-reported, not verified.",
    }


def match_job(candidate, job):
    gap = skill_gap(candidate.get("skills"), job.get("required_skills"))
    required = split_skills(job.get("required_skills"))
    score = round(100 * len(gap["demonstrated"]) / len(required)) if required else 0
    reasons = [f"Profile lists {s}." for s in gap["demonstrated"]]
    reasons.extend(f"Profile includes possibly related text for {s}; review manually." for s in gap["partial"])
    unmet = [f"{s} is not listed in the profile." for s in gap["missing"]]
    exp = (job.get("experience_requirement") or "").strip()
    if exp:
        profile_exp = (candidate.get("experience") or "").casefold()
        related = any(term in profile_exp for term in re.findall(r"[a-z0-9+#.]+", exp.casefold()))
        if related:
            reasons.append("Experience text contains terms related to the stated experience requirement.")
        else:
            unmet.append("The profile does not clearly document the stated experience requirement.")
    education = (job.get("education_requirement") or "").strip()
    if education:
        profile_education = (candidate.get("education") or "").casefold()
        terms = [term for term in re.findall(r"[a-z0-9+#.]+", education.casefold()) if len(term) > 2]
        if terms and all(term in profile_education for term in terms):
            reasons.append("Education text contains the terms listed in the job requirement.")
        else:
            unmet.append("The profile does not clearly document the stated education requirement.")
    return {"score": score, "reasons": reasons, "unmet": unmet, "gap": gap}


def recommend_careers(skills):
    present = {s.casefold() for s in split_skills(skills)}
    results = []
    for role, data in CAREER_PATHS.items():
        overlap = [s for s in data["skills"] if s.casefold() in present]
        gaps = [s for s in data["skills"] if s.casefold() not in present]
        results.append({
            "role": role.title(),
            "overlap": overlap,
            "gaps": gaps,
            "score": round(100 * len(overlap) / len(data["skills"])),
            "project": data["projects"][0],
        })
    results.sort(key=lambda item: (-item["score"], item["role"]))
    return results[:5]


def learning_plan(skills, role):
    data = CAREER_PATHS.get((role or "").strip().casefold())
    if not data:
        return []
    present = {s.casefold() for s in split_skills(skills)}
    gaps = [s for s in data["skills"] if s.casefold() not in present]
    objectives = gaps[:5]
    return [{
        "objective": skill,
        "topics": [f"{skill} fundamentals", f"Applying {skill} to a role-relevant task"],
        "project": data["projects"][0],
        "milestone": f"Complete a small project demonstrating {skill}.",
        "estimated_weeks": 2,
    } for skill in objectives]


def score_answer(question, answer):
    """Return a rubric-driven score and quoted answer evidence; never an ability claim."""
    answer = (answer or "").strip()
    if question["kind"] == "multiple_choice":
        correct = answer == str(question.get("correct_choice", ""))
        return {
            "score": 100 if correct else 0,
            "evidence": f"Selected option: {answer or '(blank)'}.",
            "explanation": "The selected option " + ("matches" if correct else "does not match") + " the template's keyed answer.",
            "rubric": "100: keyed option selected; 0: other or blank option.",
        }
    words = answer.split()
    keywords = question.get("rubric_keywords", [])
    hits = [word for word in keywords if word.casefold() in answer.casefold()]
    if not words:
        score = 0
        explanation = "No answer was provided, so the rubric criteria could not be evidenced."
    else:
        coverage = len(hits) / max(1, len(keywords))
        structure = min(len(words) / 60, 1)
        score = round(100 * (0.8 * coverage + 0.2 * structure))
        explanation = (
            f"Text rubric terms found: {', '.join(hits) if hits else 'none'}. "
            "This lexical check is a review aid and cannot establish understanding."
        )
    return {
        "score": score,
        "evidence": answer[:1200],
        "explanation": explanation,
        "rubric": "80%: presence of listed rubric terms; 20%: response completeness (up to 60 words). Human review is required.",
    }
