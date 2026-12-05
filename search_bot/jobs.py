from html import escape

from sqlalchemy import select

from .config import utcnow
from .contracts import canonical_url
from .models import JobListing, JobSearch, Resume, User
from .resumes import read_profile


def search_jobs(db, discovery, user_id, resume_id, role, years, location):
    if not role.strip() or len(role) > 250 or not location.strip() or not 0 <= years <= 80:
        raise ValueError("Provide a role, a location preference and 0–80 years of experience.")
    with db.session() as session:
        resume = session.get(Resume, resume_id)
        if resume is None or resume.user_id != user_id:
            raise ValueError("Resume does not belong to this user.")
        skills = read_profile(db, resume).get("skills", [])
    openings = sorted(discovery.jobs(role, years, location, skills), key=lambda row: -row.match_score)
    with db.session.begin() as session:
        search = JobSearch(user_id=user_id, resume_id=resume_id, job_role=role,
                           years_experience=years, location_pref=location)
        session.add(search)
        session.flush()
        search_id = search.id
        seen = set()
        for opening in openings:
            url = str(opening.apply_url)
            key = canonical_url(url)
            if key in seen:
                continue
            seen.add(key)
            session.add(JobListing(
                job_search_id=search_id, title=opening.title, company=opening.company,
                location=opening.location, work_mode=opening.work_mode[:40], apply_url=url,
                match_score=opening.match_score, match_summary=opening.match_summary, notes=opening.notes,
            ))
    return search_id


def email_results(db, mailer, search_id):
    with db.lock(f"job-email:{search_id}"):
        with db.session.begin() as session:
            search = session.get(JobSearch, search_id)
            if search is None:
                raise ValueError("Unknown job search.")
            if search.email_sent_at:
                return
            if search.email_claimed_at:
                raise RuntimeError("Previous SMTP attempt needs reconciliation.")
            user = session.get(User, search.user_id)
            listings = list(session.scalars(select(JobListing).where(
                JobListing.job_search_id == search_id
            ).order_by(JobListing.match_score.desc(), JobListing.id)))
            search.email_claimed_at = utcnow()
        text = [f"Job search results for {search.job_role} — {search.location_pref}"]
        html = [f"<h1>{escape(text[0])}</h1>"]
        if not listings:
            text.append("No verified matching openings were found.")
            html.append(f"<p>{text[-1]}</p>")
        for listing in listings:
            title = f"{listing.title} at {listing.company}"
            location = f"{listing.location} ({listing.work_mode})"
            text.append(f"{title}\n{location}\n{listing.match_summary}\n"
                        f"Apply: {listing.apply_url}\nNotes: {listing.notes}")
            html.append(
                f"<h2>{escape(title)}</h2><p>{escape(location)}</p>"
                f"<p>{escape(listing.match_summary)}</p>"
                f'<p><a href="{escape(listing.apply_url, quote=True)}">Apply</a></p>'
                f"<p>{escape(listing.notes)}</p>"
            )
        subject = f"Job search results for {' '.join(search.job_role.split())}"
        mailer.send(user.email, subject, "\n\n".join(text), "\n".join(html))
        with db.session.begin() as session:
            session.get(JobSearch, search_id).email_sent_at = utcnow()
            for listing in listings:
                current = session.get(JobListing, listing.id)
                if current.status == "found":
                    current.status = "emailed"

