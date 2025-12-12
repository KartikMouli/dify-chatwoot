
import asyncio
import aiohttp
import aiosqlite
import time
import json
import logging
from datetime import datetime

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Configuration
CHATWOOT_BASE_URL = "https://*/api/v1"
CHATWOOT_API_TOKEN = "*"
ACCOUNT_ID = "1"
DIFY_API_URL = "https://*/v1/chat-messages"
DIFY_API_KEY = "Bearer *"
DB_NAME = "conversations.db"

# Initialize database
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute('''CREATE TABLE IF NOT EXISTS conversations
                            (id INTEGER PRIMARY KEY, 
                             chatwoot_id INTEGER, 
                             dify_id TEXT, 
                             last_message_id INTEGER)''')
        await db.execute('''CREATE TABLE IF NOT EXISTS messages
                            (id INTEGER PRIMARY KEY,
                             conversation_id INTEGER,
                             content TEXT,
                             is_from_user BOOLEAN,
                             timestamp INTEGER,
                             FOREIGN KEY (conversation_id) REFERENCES conversations (id))''')
        await db.commit()
    logging.info("Database initialization completed")

# Get open conversations
async def get_open_conversations(session):
    url = f"{CHATWOOT_BASE_URL}/accounts/{ACCOUNT_ID}/conversations"
    headers = {"api_access_token": CHATWOOT_API_TOKEN, "Authorization": f"Bearer {CHATWOOT_API_TOKEN}"}
    params = {"status": "open"}
    try:
        async with session.get(url, headers=headers, params=params) as response:
            response.raise_for_status()
            data = await response.json()
            conversations = data.get('data', {}).get('payload', [])
            logging.info(f"Successfully retrieved {len(conversations)} open conversations")
            return conversations
    except aiohttp.ClientError as e:
        logging.error(f"Error occurred while getting open conversations: {str(e)}")
        return []

# Check if conversation has been handed over to human agent
async def is_handed_over(session, conversation_id):
    """Check if conversation has 'needs-human' label (meaning it's been handed over)"""
    url = f"{CHATWOOT_BASE_URL}/accounts/{ACCOUNT_ID}/conversations/{conversation_id}/labels"
    headers = {"api_access_token": CHATWOOT_API_TOKEN}
    try:
        async with session.get(url, headers=headers) as response:
            response.raise_for_status()
            data = await response.json()
            logging.info(f"Labels API response for conversation {conversation_id}: {data}")
            
            # Handle different possible response formats
            labels = []
            if isinstance(data, list):
                # Response is directly a list of labels
                labels = data
            elif isinstance(data, dict):
                # Response is a dict, labels might be under 'payload' or directly
                labels = data.get('payload', data.get('labels', []))
            
            # Labels might be strings or objects with 'title'/'name' field
            label_names = []
            for label in labels:
                if isinstance(label, str):
                    label_names.append(label.lower())
                elif isinstance(label, dict):
                    label_names.append(label.get('title', label.get('name', '')).lower())
            
            is_handover = "needs-human" in label_names
            logging.info(f"Conversation {conversation_id} label_names: {label_names}, is_handed_over: {is_handover}")
            return is_handover
    except aiohttp.ClientError as e:
        logging.error(f"Error checking labels for conversation {conversation_id}: {str(e)}")
        return False

# Send message to Chatwoot
async def send_message_to_chatwoot(session, conversation_id, content):
    url = f"{CHATWOOT_BASE_URL}/accounts/{ACCOUNT_ID}/conversations/{conversation_id}/messages"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json"
    }
    data = {
        "content": content,
        "message_type": "outgoing"
    }
    try:
        async with session.post(url, headers=headers, json=data) as response:
            response.raise_for_status()
            result = await response.json()
            logging.info(f"Successfully sent message to conversation {conversation_id}")
            return result
    except aiohttp.ClientError as e:
        logging.error(f"Error occurred while sending message to Chatwoot: {str(e)}")
        return None

# Get or create Dify conversation
async def get_or_create_dify_conversation(session, user_message, user_email, dify_conversation_id=None):
    headers = {
        "Authorization": DIFY_API_KEY,
        "Content-Type": "application/json"
    }
    data = {
        "inputs": {},
        "query": user_message,
        "response_mode": "blocking",
        "conversation_id": dify_conversation_id or "",
        "user": user_email,
    }
    try:
        async with session.post(DIFY_API_URL, headers=headers, json=data) as response:
            response.raise_for_status()
            result = await response.json()
            logging.info(f"Successfully received response from Dify, conversation ID: {result['conversation_id']}, user: {user_email}")
            return result['conversation_id'], result['answer']
    except aiohttp.ClientError as e:
        logging.error(f"Error occurred while calling Dify API: {str(e)}")
        return None, None

# Update database
async def update_db(chatwoot_id, dify_id, last_message_id, message_content, is_from_user):
    try:
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("INSERT OR REPLACE INTO conversations (chatwoot_id, dify_id, last_message_id) VALUES (?, ?, ?)",
                            (chatwoot_id, dify_id, last_message_id))
            cursor = await db.execute("SELECT last_insert_rowid()")
            conversation_id = await cursor.fetchone()
            await db.execute("INSERT INTO messages (conversation_id, content, is_from_user, timestamp) VALUES (?, ?, ?, ?)",
                            (conversation_id[0], message_content, is_from_user, int(time.time())))
            await db.commit()
        logging.info(f"Successfully updated database, conversation ID: {chatwoot_id}")
    except aiosqlite.Error as e:
        logging.error(f"Error occurred while updating database: {str(e)}")

# Get stored Dify conversation ID
async def get_stored_dify_conversation_id(chatwoot_id):
    try:
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("SELECT dify_id FROM conversations WHERE chatwoot_id = ?", (chatwoot_id,)) as cursor:
                result = await cursor.fetchone()
        if result:
            logging.info(f"Retrieved stored Dify conversation ID: {result[0]} (Chatwoot ID: {chatwoot_id})")
        else:
            logging.info(f"No Dify conversation ID found for Chatwoot ID {chatwoot_id}")
        return result[0] if result else None
    except aiosqlite.Error as e:
        logging.error(f"Error occurred while getting Dify conversation ID from database: {str(e)}")
        return None

# Check unreplied messages
async def check_unreplied_messages(session):
    conversations = await get_open_conversations(session)
    unreplied_messages = []
    for conv in conversations:
        try:
            chatwoot_id = conv['id']
            messages = conv.get('messages', [])
            last_message = messages[-1] if messages else None
            if last_message:
                sender = last_message.get('sender', {})
                if sender.get('type') == 'contact':
                    # Skip if conversation has been handed over to human agent
                    if await is_handed_over(session, chatwoot_id):
                        logging.info(f"Skipping conversation {chatwoot_id} - already handed over to human agent")
                        continue
                    
                    async with aiosqlite.connect(DB_NAME) as db:
                        async with db.execute("SELECT last_message_id FROM conversations WHERE chatwoot_id = ?", (chatwoot_id,)) as cursor:
                            result = await cursor.fetchone()
                    if not result or result[0] < last_message['id']:
                        unreplied_messages.append({
                            'conversation_id': chatwoot_id,
                            'customer_email': conv.get('meta', {}).get('sender', {}).get('email', 'unknown'),
                            'message_content': last_message.get('content', ''),
                            'last_reply': await get_last_reply(messages),
                            'timestamp': last_message.get('created_at', 0)
                        })
        except KeyError as e:
            logging.error(f"KeyError while processing conversation {conv.get('id', 'unknown')}: {str(e)}")
            logging.debug(f"Conversation data: {json.dumps(conv, indent=2)}")
        except Exception as e:
            logging.error(f"Unknown error occurred while processing conversation: {str(e)}")
    
    logging.info(f"Detected {len(unreplied_messages)} unreplied messages")
    return unreplied_messages

# Get the last reply
async def get_last_reply(messages):
    for message in reversed(messages):
        sender = message.get('sender', {})
        if sender.get('type') == 'user':
            return message.get('content', '')
    return "No reply yet"

# Check if AI response indicates it doesn't know the answer
def should_handover_to_agent(ai_response):
    """Check if the AI response indicates it doesn't know the answer"""
    uncertainty_phrases = [
        "i don't know",
        "i'm not sure",
        "i cannot help",
        "i am unable to",
        "please contact",
        "speak to a human",
        "talk to an agent",
        "outside my knowledge",
        "beyond my capabilities",
        "i don't have information",
        "cannot answer",
        "unable to answer",
        "[handover]",  # Special trigger you can configure in Dify
    ]
    response_lower = ai_response.lower()
    return any(phrase in response_lower for phrase in uncertainty_phrases)

# Hand over conversation to a human agent
async def handover_to_agent(session, conversation_id, team_id=None, message=None):
    """Hand over conversation to a human agent by adding a label"""
    
    # Option 1: Assign to a team (if team_id is provided)
    if team_id:
        url = f"{CHATWOOT_BASE_URL}/accounts/{ACCOUNT_ID}/conversations/{conversation_id}/assignments"
        headers = {
            "api_access_token": CHATWOOT_API_TOKEN,
            "Content-Type": "application/json"
        }
        data = {"team_id": team_id}
        try:
            async with session.post(url, headers=headers, json=data) as response:
                response.raise_for_status()
                logging.info(f"Conversation {conversation_id} assigned to team {team_id}")
        except aiohttp.ClientError as e:
            logging.error(f"Error assigning to team: {str(e)}")
    
    # Option 2: Add a label to flag for human attention
    label_url = f"{CHATWOOT_BASE_URL}/accounts/{ACCOUNT_ID}/conversations/{conversation_id}/labels"
    headers = {"api_access_token": CHATWOOT_API_TOKEN, "Content-Type": "application/json"}
    try:
        async with session.post(label_url, headers=headers, json={"labels": ["needs-human"]}) as response:
            response_text = await response.text()
            logging.info(f"Label API response status: {response.status}, body: {response_text}")
            response.raise_for_status()
            logging.info(f"Added 'needs-human' label to conversation {conversation_id}")
    except aiohttp.ClientError as e:
        logging.error(f"Error adding label: {str(e)}")
    
    # Send a message explaining the handover
    if message:
        await send_message_to_chatwoot(session, conversation_id, message)

# Main loop
async def main():
    logging.info("Starting Chatwoot-Dify integration script")
    await init_db()
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                logging.info("Starting new check cycle")
                unreplied = await check_unreplied_messages(session)
                if unreplied:
                    logging.info("Found unreplied messages:")
                    for msg in unreplied:
                        logging.info(f"Conversation ID: {msg['conversation_id']}")
                        logging.info(f"Customer email: {msg['customer_email']}")
                        logging.info(f"Customer message: {msg['message_content']}")
                        logging.info(f"Last reply: {msg['last_reply']}")
                        logging.info(f"Message time: {datetime.fromtimestamp(msg['timestamp'])}")
                        logging.info("---")

                        # Process unreplied messages
                        dify_conversation_id = await get_stored_dify_conversation_id(msg['conversation_id'])
                        dify_conversation_id, ai_response = await get_or_create_dify_conversation(
                            session,
                            msg['message_content'], 
                            msg['customer_email'],
                            dify_conversation_id
                        )
                        if ai_response:
                            # Check if handover is needed
                            if should_handover_to_agent(ai_response):
                                # Remove the trigger phrase from the response if present
                                clean_response = ai_response.lower().replace("[handover]", "").strip()
                                
                                # Send a handover message to customer
                                handover_message = clean_response if clean_response and len(clean_response) > 20 else "I'll connect you with a human agent who can better assist you. Please wait a moment."
                                
                                await handover_to_agent(
                                    session, 
                                    msg['conversation_id'], 
                                    team_id=None,  # Set your team ID here if you have one
                                    message=handover_message
                                )
                                
                                # Update DB to mark message as processed
                                await update_db(msg['conversation_id'], dify_conversation_id, msg['timestamp'], 
                                                msg['message_content'], True)
                                logging.info(f"Conversation {msg['conversation_id']} handed over to human agent")
                            else:
                                # Normal AI response
                                sent_message = await send_message_to_chatwoot(session, msg['conversation_id'], ai_response)
                                if sent_message:
                                    await update_db(msg['conversation_id'], dify_conversation_id, sent_message['id'], 
                                                    msg['message_content'], True)
                                    await update_db(msg['conversation_id'], dify_conversation_id, sent_message['id'], 
                                                    ai_response, False)
                                    logging.info(f"Replied to conversation {msg['conversation_id']}")
                else:
                    logging.info("No unreplied messages found")
            except Exception as e:
                logging.error(f"Error occurred in main loop: {str(e)}", exc_info=True)
            
            await asyncio.sleep(5)

if __name__ == "__main__":
    asyncio.run(main())
