from typing import Dict, Any
import json
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from graph.state import InterviewState
from services.groq_client import get_llm, get_json_llm
from prompts.system import get_system_prompt
from prompts.rubric import get_rubric_prompt

llm = get_llm()
json_llm = get_json_llm()

def format_transcript(messages):
    transcript = ""
    for msg in messages:
        if isinstance(msg, HumanMessage):
            transcript += f"Candidate: {msg.content}\n"
        elif isinstance(msg, AIMessage):
            transcript += f"Interviewer: {msg.content}\n"
    return transcript.replace("{", "{{").replace("}", "}}")

def greeter(state: InterviewState):
    mode = state.get("interview_mode", "exam")
    name = state.get("candidate_name", "there")
    
    greetings = {
        "exam": f"Hi {name}, welcome to your Cuemath tutor screener. We'll have a short voice conversation to understand your communication style with children. How are you feeling today?",
        "hr": f"Hi {name}, great to meet you! I'm Alex, your HR interviewer today. I'll be asking a few questions to get to know you better. How are you doing?",
        "technical": f"Hey {name}, welcome! I'm Jordan and I'll be your technical interviewer today. I've had a chance to look over your background — excited to dive in. How are you?",
        "gd": f"Hi {name}! I'm Morgan, your Group Discussion facilitator today. We're going to debate a topic together — I'll play an active participant so it feels as real as possible. Ready to jump in?",
    }
    greeting = greetings.get(mode, greetings["hr"])
    return {"messages": [AIMessage(content=greeting)], "current_phase": "greeting", "questions_asked": []}

def question_selector(state: InterviewState):
    mode = state.get("interview_mode", "exam")
    safe_resume = state.get("resume_text", "No resume provided.")[:5000].replace("{", "{{").replace("}", "}}")
    
    system_prompt = get_system_prompt(mode)
    sys_msg = SystemMessage(content=system_prompt.format(
        candidate_name=state.get("candidate_name", "there"),
        resume_text=safe_resume
    ))
    
    # Mode-specific instruction for question selection
    instructions = {
        "exam": "Ask the next tutor-screening question focusing on clarity, warmth, patience, simplification for kids, and fluency. Keep it natural and concise.",
        "hr": "Please ask the next HR question from your question bank that hasn't been asked yet. Keep it brief and conversational.",
        "technical": "Ask the next technical question about a specific part of their resume that hasn't been explored yet. Be specific and targeted.",
        "gd": "Introduce the discussion topic if you haven't already, or introduce a new angle / counterpoint to keep the debate alive. Stay sharp and brief.",
    }
    prompt = instructions.get(mode, instructions["hr"])
    
    history = state["messages"][-6:] if len(state["messages"]) > 6 else state["messages"]
    messages = [sys_msg] + history + [HumanMessage(content=prompt)]
    response = llm.invoke(messages)
    
    return {"messages": [response], "current_phase": "question", "followup_count": 0}

def responder(state: InterviewState):
    mode = state.get("interview_mode", "exam")
    safe_resume = state.get("resume_text", "No resume provided.")[:5000].replace("{", "{{").replace("}", "}}")
    
    system_prompt = get_system_prompt(mode)
    sys_msg = SystemMessage(content=system_prompt.format(
        candidate_name=state.get("candidate_name", "there"),
        resume_text=safe_resume
    ))
    
    history = state["messages"][-6:] if len(state["messages"]) > 6 else state["messages"]
    messages = [sys_msg] + history
    
    response = llm.invoke(messages)
    return {"messages": [response], "followup_count": state.get("followup_count", 0) + 1, "current_phase": "followup"}

def followup_decider(state: InterviewState):
    # Pure routing node — logic lives in edges.py
    return {}

def edge_case_handler(state: InterviewState):
    mode = state.get("interview_mode", "exam")
    prompts = {
        "exam": "Could you share a concrete example of how you'd explain that to a child?",
        "hr": "I'd love to hear a bit more about that. Could you walk me through a specific example?",
        "technical": "Interesting — could you give me more technical detail on how that actually worked?",
        "gd": "That's an interesting point — could you expand on your reasoning a bit more?",
    }
    msg = prompts.get(mode, prompts["hr"])
    return {"messages": [AIMessage(content=msg)], "current_phase": "followup"}

def closer(state: InterviewState):
    mode = state.get("interview_mode", "exam")
    closers = {
        "exam": "Thanks for your time today. This concludes the tutor screener. We'll review your communication and tutoring style and get back to you soon.",
        "hr": "That's all the questions I have for today! It was really lovely getting to know you. The team will review this and be in touch soon. Best of luck!",
        "technical": "That wraps up our technical session! Really enjoyed exploring your background. The team will be in touch with feedback. Have a great day!",
        "gd": "Great discussion today — you brought some really solid arguments to the table! That's a wrap on our GD session. The feedback will be shared with you soon.",
    }
    msg = closers.get(mode, closers["hr"])
    return {"messages": [AIMessage(content=msg)], "current_phase": "closer"}

def assessor(state: InterviewState):
    mode = state.get("interview_mode", "exam")
    transcript = format_transcript(state["messages"])
    transcript = transcript[-25000:]
    
    rubric_prompt = get_rubric_prompt(mode)
    if mode == "exam":
        prompt = rubric_prompt.format(transcript=transcript, interaction_metrics="{}")
    else:
        prompt = rubric_prompt.format(transcript=transcript)
    
    raw_content = ""
    try:
        response = json_llm.invoke([HumanMessage(content=prompt)])
        raw_content = response.content
        import re
        match = re.search(r'\{.*\}', raw_content, re.DOTALL)
        if match:
            json_str = match.group(0)
            assessment = json.loads(json_str)
        else:
            assessment = json.loads(raw_content.replace("```json", "").replace("```", "").strip())
    except Exception as e:
        error_msg = str(e)
        content_preview = raw_content[:200] if raw_content else "No content generated."
        assessment = {
            "error": f"Parse Error: {error_msg} | Content: {content_preview}...",
            "scores": {}, "quotes": {}, "wrong_answers": []
        }
        
    return {"assessment": assessment, "current_phase": "finished"}
