import os
import re
from fastapi import FastAPI, Request
from github import Github, Auth
from groq import Groq
from dotenv import load_dotenv
load_dotenv()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

app = FastAPI()
auth = Auth.Token(GITHUB_TOKEN)
g = Github(auth=auth)
groq_client = Groq(api_key=GROQ_API_KEY)

def clean_code_block(text):
    return text.replace("```python", "").replace("```", "").strip()

def ask_groq(prompt, system_role="You are a helpful assistant"):
    resp = groq_client.chat.completions.create(
        messages=[
            {"role": "system", "content": system_role},
            {"role": "user", "content": prompt}
        ],
        model="llama-3.3-70b-versatile",
        temperature=0.1
    )
    return resp.choices[0].message.content

def generate_solution_pack(task):
    # Генерация кода
    prompt_code = f"""
    Задача: {task}
    Верни ответ в формате:
    FILENAME: <имя_файла.py>
    CODE: <код>
    """
    raw_code = ask_groq(prompt_code, "You are a Senior Python Dev. Output clean code.")
    try:
        filename = raw_code.split("FILENAME:")[1].split("CODE:")[0].strip()
        code = clean_code_block(raw_code.split("CODE:")[1].strip())
    except:
        filename = "solution.py"
        code = clean_code_block(raw_code)
        
    # Генерация тестов
    prompt_test = f"""
    Напиши тесты (unittest) для этого кода:
    Файл: {filename}
    Код: {code}
    Верни ТОЛЬКО код тестов.
    """
    test_code = clean_code_block(ask_groq(prompt_test, "You are a QA Engineer."))
    return filename, code, test_code

def review_code(diff_text):
    prompt = f"""
    Ты - Code Reviewer. Проанализируй git diff.
    DIFF: {diff_text[:6000]}
    
    Если код ИДЕАЛЕН, напиши только: LGTM
    Если есть проблемы, опиши их списком на русском.
    """
    return ask_groq(prompt)

def fix_code(original_code, review_comments):
    prompt = f"""
    Исправь код согласно замечаниям ревьюера.
    
    КОД:
    {original_code}
    
    ЗАМЕЧАНИЯ:
    {review_comments}
    
    Верни ТОЛЬКО исправленный код (без маркдауна).
    """
    return clean_code_block(ask_groq(prompt))

@app.post("/webhook")
async def handle_webhook(request: Request):
    payload = await request.json()
    event = request.headers.get("X-GitHub-Event")
    
    # 1. ISSUE OPENED -> CODE GEN
    if event == "issues" and payload.get("action") == "opened":
        repo = g.get_repo(payload["repository"]["full_name"])
        issue = repo.get_issue(payload["issue"]["number"])
        issue.create_comment("Принято. Начинаю работу.")
        
        filename, code, test_code = generate_solution_pack(f"{issue.title}\n{issue.body}")
        
        branch_name = f"feature/{issue.number}-{filename.replace('.', '-')}"[:40]
        sb = repo.get_branch("main")
        
        try:
            repo.create_git_ref(f"refs/heads/{branch_name}", sb.commit.sha)
        except:
            pass 

        repo.create_file(filename, f"Add {filename}", code, branch=branch_name)
        repo.create_file(f"test_{filename}", f"Add tests", test_code, branch=branch_name)
        
        pr = repo.create_pull(
            title=f"Feat: {filename}",
            body=f"Closes #{issue.number}",
            head=branch_name,
            base="main"
        )
        print(f"PR Created: {pr.html_url}")

    # 2. PR OPENED -> REVIEW -> AUTO FIX
    elif event == "pull_request" and payload.get("action") in ["opened", "reopened", "synchronize"]:
        repo = g.get_repo(payload["repository"]["full_name"])
        pr = repo.get_pull(payload["number"])
        print("Reviewing PR...")
        
        # Получаем diff
        files = pr.get_files()
        diff_text = ""
        target_file = None
        
        for file in files:
            diff_text += f"File: {file.filename}\nPatch:\n{file.patch}\n\n"
            if not file.filename.startswith("test_"):
                target_file = file # Запоминаем файл с кодом (не тесты)
        
        if not diff_text or not target_file:
            return {"status": "skipped"}

        # Ревью
        review = review_code(diff_text)
        pr.create_issue_comment(f"Code Review:\n\n{review}")
        
        # Авто-фикс (если ревью плохое и не LGTM)
        if "LGTM" not in review and len(review) > 50:
            print("Fixing issues...")
            
            # Получаем текущий код файла
            file_content = repo.get_contents(target_file.filename, ref=pr.head.ref).decoded_content.decode()
            
            # Генерируем фикс
            fixed_code = fix_code(file_content, review)
            
            # Пушим фикс
            repo.update_file(
                target_file.filename,
                "Fix issues based on review",
                fixed_code,
                repo.get_contents(target_file.filename, ref=pr.head.ref).sha,
                branch=pr.head.ref
            )
            pr.create_issue_comment("Бот автоматически внес исправления на основе ревью.")
            print("Fixes pushed!")

    return {"status": "ok"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)

