import logging
import re
from pathlib import PurePath

import streamlit as st
from pydantic import ValidationError
from sqlalchemy import select

from search_bot.config import Settings, configure_logging
from search_bot.contracts import DeliveryError, DiscoveryError
from search_bot.db import Database
from search_bot.discovery import WebDiscovery
from search_bot.jobs import email_results, search_jobs
from search_bot.messaging import EmailClient
from search_bot.models import JobListing, User
from search_bot.resumes import MAX_RESUME_BYTES, MIME_TYPES, import_resume_bytes


logger = logging.getLogger(__name__)


def save_user(db, name, email):
    with db.lock(f"user-email:{email}"), db.session.begin() as session:
        user = session.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(full_name=name, email=email, timezone=db.settings.zone.key)
            session.add(user)
        else:
            user.full_name = name
        session.flush()
        return user.id


def run_search(name, email, role, years, location, upload, skills, email_me):
    if not name or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        st.error("Enter your full name and a valid email address.")
        return
    if not role or not location:
        st.error("Enter a target role and preferred location.")
        return
    if upload is None:
        st.error("Upload your résumé to start the search.")
        return
    if PurePath(upload.name).suffix.lower() not in MIME_TYPES or not 0 < upload.size <= MAX_RESUME_BYTES:
        st.error("Choose a PDF, DOCX, or UTF-8 text résumé between 1 byte and 10 MB.")
        return

    try:
        settings = Settings()
        settings.require("fernet_key", "gemini_api_key", "gemini_model", "gemini_api_base_url")
        settings.cipher()
    except ValidationError:
        st.error("Check the app settings in .env.")
        return
    except ValueError as exc:
        st.error(str(exc))
        return

    db = None
    try:
        with st.spinner("Importing your résumé and ranking live job openings…"):
            db = Database(settings)
            db.migrate()
            user_id = save_user(db, name, email)
            resume_id = import_resume_bytes(db, user_id, upload.name, upload.getvalue(), skills)
            search_id = search_jobs(db, WebDiscovery(settings), user_id, resume_id, role, years, location)
            with db.session() as session:
                listings = session.scalars(
                    select(JobListing)
                    .where(JobListing.job_search_id == search_id)
                    .order_by(JobListing.match_score.desc(), JobListing.id)
                ).all()
                results = [
                    {"Role": item.title, "Company": item.company, "Location": item.location,
                     "Work mode": item.work_mode, "Match (%)": round(item.match_score * 100),
                     "Why it matches": item.match_summary, "Notes": item.notes, "Apply": item.apply_url}
                    for item in listings
                ]
            st.session_state.latest_search = {"role": role, "results": results, "email_status": None}
        if email_me:
            with st.spinner("Emailing your search results…"):
                try:
                    email_results(db, EmailClient(settings), search_id)
                except (DeliveryError, ValueError) as exc:
                    st.session_state.latest_search["email_status"] = ("warning", f"Email delivery failed. {exc}")
                except Exception as exc:
                    logger.warning("event=ui_email_failed error_type=%s", type(exc).__name__)
                    st.session_state.latest_search["email_status"] = ("warning", "Email delivery could not be confirmed.")
                else:
                    st.session_state.latest_search["email_status"] = ("success", "The email server accepted your results.")
    except DiscoveryError as exc:
        st.error(str(exc))
    except ValueError as exc:
        if str(exc) == "Resume has no extractable text.":
            st.error("This résumé has no extractable text. Upload a text-based PDF, DOCX, or TXT file.")
        else:
            st.error("Search Bot could not read the résumé or save the search. Check the file and app settings.")
    except Exception as exc:
        logger.warning("event=ui_search_failed error_type=%s", type(exc).__name__)
        st.error("Search Bot could not complete the search. Check the résumé and terminal log.")
    finally:
        if db is not None:
            db.engine.dispose()


def main():
    configure_logging()
    st.set_page_config(page_title="Job Search | Search Bot", layout="wide")
    st.title("Find matching jobs")
    st.caption("Enter your preferences and upload your résumé to rank live job openings.")

    with st.form("job_preferences"):
        contact, preferences = st.columns(2, gap="large")
        with contact:
            st.subheader("Contact and résumé")
            name = st.text_input("Full name", max_chars=250)
            email = st.text_input("Email address", max_chars=320)
            upload = st.file_uploader("Résumé", type=[suffix[1:] for suffix in MIME_TYPES],
                                      max_upload_size=10, help="PDF, DOCX, or UTF-8 TXT")
        with preferences:
            st.subheader("Job preferences")
            role = st.text_input("Target job title", placeholder="Backend Engineer", max_chars=250)
            years = st.number_input("Years of experience", min_value=0.0, max_value=80.0, step=0.5)
            location = st.text_input("Preferred location or work mode", placeholder="Bengaluru or remote in India",
                                     max_chars=250)
            skills_text = st.text_input("Skills (optional)", max_chars=1000,
                                        help="Enter comma-separated skills to override the skills read from your résumé.")
            email_me = st.checkbox("Email me the results", value=True)
        submitted = st.form_submit_button("Search jobs", type="primary")

    if submitted:
        st.session_state.pop("latest_search", None)
        skills = [skill.strip() for skill in skills_text.split(",") if skill.strip()]
        run_search(name.strip(), email.strip().casefold(), role.strip(), years, location.strip(), upload,
                   {"skills": skills} if skills else None, email_me)

    if latest := st.session_state.get("latest_search"):
        st.subheader(f"Results for {latest['role']}")
        if status := latest["email_status"]:
            level, message = status
            if level == "success":
                st.success(message)
            else:
                st.warning(message)
        if latest["results"]:
            st.dataframe(latest["results"], hide_index=True, width="stretch",
                         column_config={"Apply": st.column_config.LinkColumn("Listing", display_text="Open listing")})
        else:
            st.info("No matching openings were returned for these preferences.")


if __name__ == "__main__":
    main()
