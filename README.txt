=========================================================================
THIS PROGRAM REQUIRES SINCH AND MICROSOFT AZURE + FOUNDRY ACCOUNTS TO RUN
=========================================================================
This project requires your own Sinch and Microsoft Azure and Microsoft Foundry accounts, along with additional setup
with Sinch. If you haven't already, create an account for all platforms before running the program.
    
SINCH:
    1. Enter one of your projects
    2. On the left side tabs, navigate to SMS, click on “get started”
    3. Walk through the project set up. During the set up, Record the project ID, app ID, key ID (also called user ID), 
       key secret (also called password), and the provided phone number. These will be necessary to run the program.
    4. Afterwards, navigate to Conversation API on the left side tabs, and click on your project. 
    5. Scroll down to webhooks, and click view details. 
    6. Edit the webhook triggers to include MESSAGE_DELIVERY and MESSAGE_INBOUND, and change the 
       target URL to https://heroics-goes-prowess.ngrok-free.dev/webhook.
    7. navigate to numbers, then verified numbers. and add any numbers you want to test to the verified numbers list.


Azure and Foundry:
    1. At home page, click on Foundry, and click “Create a Foundry Resource.”
    2. Fill in the resource group (create a new one) and name. Leave all required information as their defaults. 
       Click “Review + create.” 
    3. On the Foundry resource overview tab, click on “Go to Foundry portal.” 
    4. Create a new project. Record the API key, project endpoint, and Azure OpenAI endpoint like you did with the Sinch IDs. 

=========================================================================
ENVIRONMENT SET UP
=========================================================================
Step 1: Install Dependencies

    run in the terminal at project root: 'python -m pip install -r requirements.txt'

Step 2: Environment variables

    Create a new .env file, and add your Sinch and Foundry keys following the naming convention:
    FOUNDRYAPIKEY = 
    FOUNDRYOPENAIENDPOINT = 
    FOUNDRYPROJECTENDPOINT = 
    SINCHPROJECTID = 
    SINCHAPPID = 
    SINCHUSER = #also called key id
    SINCHPASSWORD = #also called key secret
    SINCHPHONENUMBER = +1(your sinch number)

Step 3: Azure login
    In your terminal at project root, enter ‘az login’, and login to your Microsoft Azure account. Select your project. 

Step 4: Initial phone number set up    
    In mock_people_database.py, fill in entries with at least one user with 'tutor' entered as their role.


=========================================================================
RUNNING THE PROGRAM
=========================================================================
TO RUN LOCAL HOST:
    To send messages to the system, enter in the terminal 'ngrok http 5000'. 
    In separate terminal, run 'python sinch_module.py'

    You can now text your sinch number.

TO RUN SYSTEM WITHOUT TEXT MESSAGES:
    Fill in call_sinch with the message and phone number you want. run call_sinch.py in terminal.


=========================================================================
RUNNING EVALUATIONS
=========================================================================
Run from the project root (the folder with `database.py`):

    python eval/run_eval.py --list                  # List all cases (doesn't call the model)
    python eval/run_eval.py                         # Run every case
    python eval/run_eval.py --cases eval/hypothetical_interactions.json --list #just list each case
    #These are real calls to the deployed Foundry agent, so they use tokens.


=========================================================================
FILE OVERVIEW
=========================================================================

    sinch_module.py                 - main program, flask webhook
    call_sinch.py                   - calls sinch_module.py without having to text
    foundry_module.py               - model calls, dispatch, and establishes tool permissions
    database.py                     - returns database information and makes changes to database 
    init_agents.py                  - Creates and updates model, holds model instructions
    init_tools.py                   - describes tool schemas
    mock_people_database.csv        - holds user information
    mock_schedule.csv               - holds routine schedule
    mock_temp_apps.csv              - holds temporary changes to schedule, hides associated mock_schedule appointment
    hypothetical_interactions.json  - describes schema for test interactions
    check_tools.py                  - Checks schemas match methods
    run_eval.py                     - Test and record model correctness