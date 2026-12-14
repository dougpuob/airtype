import LoginOutlinedIcon from "@mui/icons-material/LoginOutlined";
import {
  Box,
  List,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Paper,
  Stack,
  Tab,
  Tabs,
  Typography
} from "@mui/material";
import type { ComponentType, ReactNode } from "react";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { ThreadsLoginPage } from "../../pages/ThreadsLoginPage";

/**
 * Registry of services that are logged in through a server-side browser.
 * To add a service later, add one entry here; the section lists every entry.
 */
export type ServiceLogin = {
  id: string;
  label: string;
  description: string;
  icon: ReactNode;
  Panel: ComponentType;
};

export const serviceLogins: ServiceLogin[] = [
  {
    id: "threads",
    label: "Threads",
    description: "Saved browser session used to resolve Threads share links.",
    icon: <LoginOutlinedIcon />,
    Panel: ThreadsLoginPage
  }
];

export function ServiceLoginsSection() {
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get("service");
  const initial = serviceLogins.find((service) => service.id === requested) ?? serviceLogins[0];
  const [selectedId, setSelectedId] = useState(initial?.id ?? "");
  const selected = serviceLogins.find((service) => service.id === selectedId) ?? serviceLogins[0];

  function selectService(id: string) {
    setSelectedId(id);
    const params = new URLSearchParams(searchParams);
    params.set("service", id);
    setSearchParams(params, { replace: true });
  }

  if (!selected) {
    return <Typography color="text.secondary">No services are set up for login yet.</Typography>;
  }

  const Panel = selected.Panel;
  const showPicker = serviceLogins.length > 1;

  return (
    <Stack spacing={2}>
      <Box>
        <Typography variant="h3">Service Logins</Typography>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
          Sign in to a service in a browser on the server and save the session for AirType.
        </Typography>
      </Box>

      {showPicker ? (
        <Paper variant="outlined" sx={{ px: 1 }}>
          <Tabs
            value={selected.id}
            onChange={(_, value: string) => selectService(value)}
            variant="scrollable"
            scrollButtons="auto"
            allowScrollButtonsMobile
          >
            {serviceLogins.map((service) => (
              <Tab key={service.id} value={service.id} label={service.label} icon={service.icon as React.ReactElement} iconPosition="start" />
            ))}
          </Tabs>
        </Paper>
      ) : (
        <Paper variant="outlined" sx={{ p: 1 }}>
          <List dense disablePadding>
            {serviceLogins.map((service) => (
              <ListItemButton key={service.id} selected sx={{ borderRadius: 1.5 }} onClick={() => selectService(service.id)}>
                <ListItemIcon sx={{ minWidth: 34 }}>{service.icon}</ListItemIcon>
                <ListItemText
                  primary={service.label}
                  secondary={service.description}
                  primaryTypographyProps={{ fontSize: 13, fontWeight: 700 }}
                  secondaryTypographyProps={{ fontSize: 11.5 }}
                />
              </ListItemButton>
            ))}
          </List>
        </Paper>
      )}

      <Panel />
    </Stack>
  );
}
